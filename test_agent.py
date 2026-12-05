from unittest.mock import patch, MagicMock
from PIL import Image
import pytest

import agent


@pytest.fixture(autouse=True)
def _restore_current_game():
    saved = agent.current_game
    yield
    agent.current_game = saved


def make_config(**overrides):
    config = {
        "backend_url": "https://hub.dualbladex.org/api/ocr/credit-report",
        "agent_secret": "test-secret-123",
        "burst_duration_seconds": 6,
        "region": {"left": 10, "top": 20, "width": 100, "height": 30},
    }
    config.update(overrides)
    return config


class TestCaptureAndSend:
    @patch("agent.requests.post")
    @patch("agent.ImageGrab.grab")
    def test_sends_the_cropped_region_to_the_correct_url_with_the_secret_header(self, mock_grab, mock_post):
        mock_grab.return_value = Image.new("RGB", (1920, 1080))
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"credits": 4900})

        agent.capture_and_send(make_config())

        mock_post.assert_called_once()
        call_args = mock_post.call_args
        assert call_args.args[0] == "https://hub.dualbladex.org/api/ocr/credit-report"
        assert call_args.kwargs["headers"]["X-Agent-Secret"] == "test-secret-123"

    @patch("agent.requests.post")
    @patch("agent.ImageGrab.grab")
    def test_sends_a_correctly_sized_crop_matching_the_calibrated_region(self, mock_grab, mock_post):
        # grab_region hands the bbox to ImageGrab, so the mock returns a bbox-sized image.
        mock_grab.return_value = Image.new("RGB", (150, 45))
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"credits": 4900})

        agent.capture_and_send(make_config(region={"left": 0, "top": 0, "width": 150, "height": 45}))

        assert mock_grab.call_args.kwargs["bbox"] == (0, 0, 150, 45)
        from io import BytesIO
        assert Image.open(BytesIO(mock_post.call_args.kwargs["data"])).size == (150, 45)

    @patch("agent.requests.post")
    @patch("agent.ImageGrab.grab")
    def test_an_already_cropped_image_is_sent_as_is_without_grabbing_again(self, mock_grab, mock_post):
        """
        The main loop crops on its own timing tick and hands the crop to a
        worker (fix #5/#6), so this must neither re-grab nor re-crop - a
        second crop would slice a region-sized offset out of an already
        region-sized image.
        """
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"credits": 4900})
        already_cropped = Image.new("RGB", (150, 45))

        agent.capture_and_send(make_config(), cropped=already_cropped)

        mock_grab.assert_not_called()
        from io import BytesIO
        sent_image = Image.open(BytesIO(mock_post.call_args.kwargs["data"]))
        assert sent_image.size == (150, 45)

    @patch("agent.requests.post")
    @patch("agent.ImageGrab.grab")
    def test_handles_a_network_failure_without_crashing(self, mock_grab, mock_post):
        import requests
        mock_grab.return_value = Image.new("RGB", (1920, 1080))
        mock_post.side_effect = requests.exceptions.ConnectionError("could not connect")

        agent.capture_and_send(make_config())  # must not raise

    @patch("agent.requests.post")
    @patch("agent.ImageGrab.grab")
    def test_handles_each_real_backend_status_code_without_crashing(self, mock_grab, mock_post, capsys):
        mock_grab.return_value = Image.new("RGB", (1920, 1080))

        for status in (200, 401, 422, 503, 418):
            mock_post.return_value = MagicMock(
                status_code=status,
                json=lambda: {"credits": 4900},
                text="some error text",
            )
            agent.capture_and_send(make_config())  # must not raise for any real status code

        output = capsys.readouterr().out
        assert "401" in output
        assert "422" in output
        assert "503" in output


class TestConsecutiveFailureTracker:
    # Read from the module rather than hardcoded, so retuning the real
    # threshold can't leave these tests quietly asserting the old value.
    THRESHOLD = agent.CONSECUTIVE_FAILURES_BEFORE_EARLY_EXIT

    UNARMED = agent.CONSECUTIVE_FAILURES_BEFORE_EARLY_EXIT_UNARMED

    def armed_tracker(self):
        """
        A tracker that has seen the menu, which since fix #14 is what lets
        a run of 422s end a burst at the short threshold. Most of these
        tests are about the counting, so they start from there.
        """
        tracker = self.tracker()
        tracker.record_status(200)
        return tracker

    def tracker(self):
        return agent.ConsecutiveFailureTracker(threshold=self.THRESHOLD, unarmed_threshold=self.UNARMED)

    def test_does_not_exit_early_before_reaching_the_threshold(self):
        tracker = self.armed_tracker()
        for _ in range(self.THRESHOLD - 1):
            tracker.record_status(422)
        assert tracker.should_early_exit() is False

    def test_exits_early_once_the_threshold_is_reached(self):
        tracker = self.armed_tracker()
        for _ in range(self.THRESHOLD):
            tracker.record_status(422)
        assert tracker.should_early_exit() is True

    def test_a_burst_that_never_read_anything_never_exits_early(self):
        """
        Fix #14, and the whole reason the threshold could be cut to 0.5s.
        A long run of 422s means "the menu has gone" only if the menu was
        ever there. The same run at the START of a burst means the
        opposite - the menu's fade-in draws the panel before the label is
        legible, and a B press that was really a close opens nothing at
        all - and ending a burst that had not begun is the mistake the old
        1.5 seconds was slack for.

        Such a burst still ends, on the longer unarmed threshold - the old
        1.5 seconds, unchanged. Without that a B-toggle close would capture
        for the whole burst duration, which is the cost that made deleting
        the early exit outright a bad trade.
        """
        tracker = self.tracker()
        for _ in range(self.THRESHOLD):
            tracker.record_status(422)
        assert tracker.should_early_exit() is False

    def test_a_burst_that_never_read_anything_ends_on_the_longer_threshold(self):
        tracker = self.tracker()
        for _ in range(self.UNARMED - 1):
            tracker.record_status(422)
        assert tracker.should_early_exit() is False
        tracker.record_status(422)
        assert tracker.should_early_exit() is True

    def test_the_unarmed_threshold_is_the_old_one_and_a_real_second_and_a_half(self):
        """
        Pinned as a duration, like its armed twin: the two situations it
        covers - the menu's fade-in and a B press that was really a close -
        both resolve within about a second, which is what 1.5s was chosen
        against and why it did not need to move.
        """
        assert self.UNARMED > self.THRESHOLD
        assert round(self.UNARMED * agent.CAPTURE_INTERVAL_WITHIN_BURST, 3) == agent.EARLY_EXIT_UNARMED_SECONDS

    def test_one_real_reading_is_enough_to_arm_it(self):
        tracker = self.tracker()
        for _ in range(self.THRESHOLD):
            tracker.record_status(422)   # fade-in, short of the unarmed threshold
        tracker.record_status(200)       # the menu is up
        for _ in range(self.THRESHOLD):
            tracker.record_status(422)   # and now it is gone
        assert tracker.should_early_exit() is True

    def test_a_default_tracker_uses_one_threshold_for_both(self):
        """Built with one number, it behaves like one number - the two-threshold split is opt-in."""
        tracker = agent.ConsecutiveFailureTracker(threshold=self.THRESHOLD)
        for _ in range(self.THRESHOLD):
            tracker.record_status(422)
        assert tracker.should_early_exit() is True

    def test_a_single_success_resets_the_count_back_to_zero(self):
        """
        The actual real scenario this guards against: a brief, transient
        misread mid-shopping (still a genuinely open buy menu) must not
        count toward "the menu has closed" - only a genuinely CONSECUTIVE
        run of failures should.
        """
        tracker = self.armed_tracker()
        for _ in range(self.THRESHOLD - 1):
            tracker.record_status(422)
        tracker.record_status(200)  # one success resets the streak
        for _ in range(self.THRESHOLD - 1):
            tracker.record_status(422)
        assert tracker.should_early_exit() is False  # still short of a full run

    def test_unrelated_statuses_do_not_affect_the_count_either_way(self):
        """
        401/503/network failures are different problems entirely - they
        shouldn't accidentally build toward the "menu closed" threshold,
        nor should they reset a genuine 422 streak.
        """
        tracker = self.armed_tracker()
        before = self.THRESHOLD // 2
        after = self.THRESHOLD - before
        for _ in range(before):
            tracker.record_status(422)
        tracker.record_status(401)
        tracker.record_status(None)  # network error
        tracker.record_status(503)
        for _ in range(after):
            tracker.record_status(422)
        assert tracker.should_early_exit() is True  # the streak spans the interruptions

    def test_reset_clears_the_count(self):
        tracker = self.armed_tracker()
        for _ in range(self.THRESHOLD):
            tracker.record_status(422)
        assert tracker.should_early_exit() is True
        tracker.reset()
        assert tracker.should_early_exit() is False

    def test_reset_also_disarms_it(self):
        """
        Reset marks the start of a new look at the menu, and a reading
        from the PREVIOUS look must not arm this one - otherwise a B press
        that opens nothing inherits the last burst's evidence that the
        menu was up, and the fade-in run it was meant to ignore ends the
        burst after all.
        """
        tracker = self.armed_tracker()
        tracker.reset()
        for _ in range(self.THRESHOLD):
            tracker.record_status(422)
        assert tracker.should_early_exit() is False

    def test_the_threshold_is_a_duration_of_about_half_a_second_at_the_real_capture_rate(self):
        """
        Pinned deliberately. Like the Mac Mini's consensus window, this is
        a duration expressed in readings - the count only means "0.5
        seconds" at a particular CAPTURE_INTERVAL_WITHIN_BURST, so the two
        have to be retuned together. Asserting the product rather than
        just the two numbers is the point: it is the seconds that were
        chosen, and the count is only how they get expressed.

        It was 1.5s, and the cut is fix #14: that slack existed to outlast
        a run of 422s at the start of a burst, and the arming rule above
        rules those out by construction instead.
        """
        seconds_before_early_exit = (
            agent.CONSECUTIVE_FAILURES_BEFORE_EARLY_EXIT * agent.CAPTURE_INTERVAL_WITHIN_BURST
        )
        assert round(seconds_before_early_exit, 3) == agent.EARLY_EXIT_SECONDS

    def test_the_consensus_window_on_the_mac_mini_covers_about_a_second_at_this_rate(self):
        """
        The pairing that spans two machines and two repos, which is exactly
        why it is worth pinning from the side that can actually change it.
        credit_ocr._READING_HISTORY_SIZE is 20 readings; at this file's
        capture rate that is ~1 second of history, which is the duration
        that was actually chosen. Raising the rate here without raising it
        there silently shortens how far back the consensus reaches.
        """
        mac_mini_reading_history_size = 20  # credit_ocr._READING_HISTORY_SIZE
        seconds_of_history = mac_mini_reading_history_size / agent.DEFAULT_CAPTURES_PER_SECOND
        assert round(seconds_of_history, 3) == 1.0

    def test_the_idle_check_is_short_enough_not_to_eat_the_start_of_a_short_buy_phase(self):
        """
        Fix #9's first cause. This interval is dead time between pressing B
        and the first screenshot, and at 0.5s it was longer than the gap
        between two captures by a factor of five - most of a fast look
        could be spent not looking. It should cost no more than one
        capture's worth of delay.
        """
        assert agent.IDLE_CHECK_INTERVAL <= agent.CAPTURE_INTERVAL_WITHIN_BURST

    def test_the_new_round_gap_is_no_longer_the_mac_minis_staleness_cutoff(self):
        """
        These two used to be pinned equal, and that was wrong (fix #13,
        credit_ocr.py's finding #9 there). This constant is the gap between
        two PRESSES of B; the Mac Mini's cutoff was the age of a READING,
        and the two are not the same duration at all. A buy phase is read
        in about two seconds and the round after it runs well over a
        minute, so matching them meant a correct reading was thrown away
        for most of every round.

        Nothing has to match now, because the phase id says outright which
        round a capture belongs to. This asserts the shape rather than a
        number: the Mac Mini's backstop must comfortably OUTLAST this gap,
        never equal it.
        """
        mac_mini_reading_max_age_seconds = 300  # credit_ocr._READING_MAX_AGE_SECONDS
        assert mac_mini_reading_max_age_seconds > agent.NEW_ROUND_GAP_SECONDS * 5

    def test_a_new_round_gap_comfortably_outlasts_a_whole_burst_of_captures(self):
        """
        Sanity on the two timers not fighting: a burst can run for its full
        duration and the gap is measured from the press that started it, so
        a gap shorter than a burst would classify the natural end of one
        buy phase as the start of the next.
        """
        assert agent.NEW_ROUND_GAP_SECONDS >= agent.CONSECUTIVE_FAILURES_BEFORE_EARLY_EXIT * agent.CAPTURE_INTERVAL_WITHIN_BURST


class TestTheBuyPhaseHeader:
    """
    Fix #13. The Mac Mini used to age its reading window out after twenty
    seconds purely because a reset POST can go missing, and that age also
    erased a perfectly good reading in the middle of a live round. The id
    of the buy phase now rides on every capture, so the Mac Mini can see a
    new round arrive whether or not the reset did.
    """

    @patch("agent.requests.post")
    def test_a_capture_carries_the_phase_it_was_taken_in(self, mock_post):
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"credits": 4900})
        agent.capture_and_send(make_config(), cropped=Image.new("RGB", (150, 45)), buy_phase=7)
        assert mock_post.call_args.kwargs["headers"]["X-Buy-Phase"] == "7"

    @patch("agent.requests.post")
    def test_the_reset_carries_it_too(self, mock_post):
        """
        Both messages declare the same phase, and whichever reaches the Mac
        Mini first is the one that clears the window - the other is
        recognised as already handled rather than clearing a second time
        and wiping the readings this phase has already produced.
        """
        agent.reset_history(make_config(), buy_phase=7)
        assert mock_post.call_args.kwargs["headers"]["X-Buy-Phase"] == "7"

    @patch("agent.requests.post")
    def test_no_phase_means_no_header_at_all(self, mock_post):
        """
        Absent rather than empty or zero. The Mac Mini treats a missing
        header as "this agent predates the id" and falls back to the reset
        POST alone; a header holding something meaningless would instead
        look like a real phase and clear the window on every capture.
        """
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"credits": 4900})
        agent.capture_and_send(make_config(), cropped=Image.new("RGB", (150, 45)))
        assert "X-Buy-Phase" not in mock_post.call_args.kwargs["headers"]


class TestBackpressure:
    """
    Fix #12's other half. This process can grab frames far faster than a
    2012 Mac Mini can OCR them, and the send pool's queue is unbounded, so
    asking for a rate the backend cannot retire turns the surplus into a
    backlog. Every frame in a backlog arrives late, which is worse than
    never taking it: the reading from the end of a burst lands after the
    roulette has already read the consensus.
    """

    def test_the_cap_is_about_a_second_of_captures(self):
        seconds_of_backlog = agent.MAX_PENDING_CAPTURES * agent.CAPTURE_INTERVAL_WITHIN_BURST
        assert 1.0 <= seconds_of_backlog <= 2.0

    def test_the_thresholds_hold_their_durations_at_any_capture_rate(self):
        """
        Fix #15 made the rate config-driven, which is only safe because
        everything derived from it is expressed in seconds. Turning the
        rate down used to turn 0.5s into 1s silently.
        """
        for rate in (5, 10, 20, 30):
            interval = 1.0 / rate
            assert abs(max(1, round(agent.EARLY_EXIT_SECONDS * rate)) * interval - agent.EARLY_EXIT_SECONDS) < 0.11

    def test_enough_workers_to_retire_the_capture_rate(self):
        """
        The in-flight limit has to be at least a round trip's worth of
        captures or it becomes the real ceiling on the rate, which is
        exactly what happened at 4 workers when the rate went to 10/sec.
        """
        assert agent.MAX_CONCURRENT_REQUESTS >= 1 / agent.CAPTURE_INTERVAL_WITHIN_BURST / 2


class TestResetHistory:
    @patch("agent.requests.post")
    def test_posts_to_the_correct_reset_url_derived_from_the_backend_url(self, mock_post):
        config = make_config(backend_url="https://hub.dualbladex.org/api/ocr/credit-report")
        agent.reset_history(config)

        mock_post.assert_called_once()
        called_url = mock_post.call_args.args[0]
        assert called_url == "https://hub.dualbladex.org/api/ocr/reset"

    @patch("agent.requests.post")
    def test_sends_the_correct_secret_header(self, mock_post):
        config = make_config(agent_secret="my-real-secret")
        agent.reset_history(config)

        assert mock_post.call_args.kwargs["headers"]["X-Agent-Secret"] == "my-real-secret"

    @patch("agent.requests.post")
    def test_handles_a_network_failure_without_crashing(self, mock_post):
        import requests
        mock_post.side_effect = requests.exceptions.ConnectionError("could not connect")

        agent.reset_history(make_config())  # must not raise


class _StopAfter:
    """
    A stand-in for threading.Event that reports "stopped" after a fixed
    number of checks, so heartbeat_loop's own while condition ends the
    loop exactly the way a real stop does - rather than the test breaking
    out of it some other way and proving less than it looks like it does.
    """

    def __init__(self, checks: int):
        self._remaining = checks

    def is_set(self) -> bool:
        if self._remaining <= 0:
            return True
        self._remaining -= 1
        return False


class TestHeartbeat:
    @patch("agent.requests.post")
    def test_pings_the_heartbeat_endpoint_beside_the_configured_url(self, mock_post):
        mock_post.return_value = MagicMock(status_code=200)

        agent.send_heartbeat(make_config())

        assert mock_post.call_args.args[0] == "https://hub.dualbladex.org/api/ocr/heartbeat"
        assert mock_post.call_args.kwargs["headers"]["X-Agent-Secret"] == "test-secret-123"

    @patch("agent.requests.post")
    def test_the_answer_switches_gta_watching_on_and_off(self, mock_post):
        agent.GAME_WATCH.update(False)
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"status": "ok", "game_watch": True})
        agent.send_heartbeat(make_config())
        assert agent.GAME_WATCH.wanted
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"status": "ok", "game_watch": False})
        agent.send_heartbeat(make_config())
        assert not agent.GAME_WATCH.wanted
        # An older Mac Mini sends no game_watch at all: nothing changes.
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"status": "ok"})
        agent.send_heartbeat(make_config())
        assert not agent.GAME_WATCH.wanted

    @patch("agent.requests.post")
    def test_the_answer_sets_the_current_game_and_prints_only_on_a_change(self, mock_post, capsys):
        agent.current_game = None
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"status": "ok"})
        agent.send_heartbeat(make_config())
        # An older backend sends no game: Valorant, announced once at startup.
        assert agent.reads_credits()
        assert "Game: Valorant - B key reads credits." in capsys.readouterr().out
        agent.send_heartbeat(make_config())
        assert capsys.readouterr().out == ""
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"game": "deadlock"})
        agent.send_heartbeat(make_config())
        assert not agent.reads_credits()
        assert "Game: Deadlock - B key ignored, watching the screen for bets." in capsys.readouterr().out
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"game": "gta6"})
        agent.send_heartbeat(make_config())
        assert "Game: GTA 6 - B key ignored" in capsys.readouterr().out
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"game": "valorant"})
        agent.send_heartbeat(make_config())
        assert agent.reads_credits()
        assert "Game: Valorant" in capsys.readouterr().out

    @patch("agent.requests.post")
    def test_only_a_json_object_without_game_means_valorant(self, mock_post):
        import requests
        agent.current_game = "deadlock"
        bad_json = MagicMock(status_code=200)
        bad_json.json.side_effect = ValueError("not json")
        for answer in (bad_json, MagicMock(status_code=200, json=lambda: ["ok"]),
                       MagicMock(status_code=200, json=lambda: "ok")):
            mock_post.return_value = answer
            agent.send_heartbeat(make_config())
            assert agent.current_game == "deadlock"
        mock_post.side_effect = requests.exceptions.ConnectionError("down")
        agent.send_heartbeat(make_config())
        assert agent.current_game == "deadlock"
        mock_post.side_effect = None
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"status": "ok"})
        agent.send_heartbeat(make_config())
        assert agent.current_game == "valorant"

    def test_no_answer_yet_counts_as_valorant(self):
        agent.current_game = None
        assert agent.reads_credits()

    @patch("agent.requests.post")
    def test_a_network_failure_comes_back_as_none_rather_than_raising(self, mock_post):
        import requests
        mock_post.side_effect = requests.exceptions.ConnectionError("no route to host")

        assert agent.send_heartbeat(make_config()) is None

    def test_prints_once_per_change_of_state_not_once_per_ping(self):
        # Five identical answers must produce exactly one line. At one ping
        # every 15 seconds, printing per attempt would bury the capture
        # output that is actually worth reading during a stream.
        printed = []
        with patch("builtins.print", side_effect=lambda *a: printed.append(" ".join(str(x) for x in a))):
            agent.heartbeat_loop(
                make_config(),
                _StopAfter(5),
                sender=lambda cfg: 200,
                sleep=lambda seconds: None,
            )

        assert len(printed) == 1
        assert "can see this agent" in printed[0]

    def test_prints_again_when_the_link_goes_down_and_when_it_returns(self):
        answers = iter([200, 200, None, None, 200])
        printed = []
        with patch("builtins.print", side_effect=lambda *a: printed.append(" ".join(str(x) for x in a))):
            agent.heartbeat_loop(
                make_config(),
                _StopAfter(5),
                sender=lambda cfg: next(answers),
                sleep=lambda seconds: None,
            )

        assert len(printed) == 3
        assert "can't reach the Mac Mini" in printed[1]
        assert "can see this agent" in printed[2]

    def test_a_401_names_the_secret_mismatch_rather_than_a_generic_failure(self):
        printed = []
        with patch("builtins.print", side_effect=lambda *a: printed.append(" ".join(str(x) for x in a))):
            agent.heartbeat_loop(
                make_config(),
                _StopAfter(1),
                sender=lambda cfg: 401,
                sleep=lambda seconds: None,
            )

        assert "agent_secret" in printed[0]

    def test_a_404_points_at_an_out_of_date_backend(self):
        # The specific case of pulling this agent before pulling the Mac
        # Mini: the route simply doesn't exist there yet.
        printed = []
        with patch("builtins.print", side_effect=lambda *a: printed.append(" ".join(str(x) for x in a))):
            agent.heartbeat_loop(
                make_config(),
                _StopAfter(1),
                sender=lambda cfg: 404,
                sleep=lambda seconds: None,
            )

        assert "predates the heartbeat route" in printed[0]

    def test_the_interval_fits_three_times_inside_the_mac_minis_cutoff(self):
        # Guards the pairing described beside the constant: the Mac Mini's
        # ocr_agent.HEARTBEAT_TIMEOUT_SECONDS is 45, and this interval has
        # to leave room for two dropped pings before the dashboard reports
        # the agent dead.
        assert agent.HEARTBEAT_INTERVAL_SECONDS * 3 <= 45


class TestMainLoopFixes:
    @patch("agent.ImageGrab.grab", side_effect=OSError("screen grab failed"))
    def test_a_refused_screen_grab_is_none_not_a_crash(self, _grab):
        assert agent.try_grab({"left": 0, "top": 0, "width": 10, "height": 10}) is None

    def test_a_capture_never_pairs_a_new_generation_with_the_old_phase(self):
        import threading, time
        from burst_timer import BurstTimer

        phase = agent.BuyPhase()
        seen = []

        class SlowBurst(BurstTimer):
            t = None

            def trigger(self):
                new = super().trigger()  # the real generation bump
                self.t = threading.Thread(target=lambda: seen.append(phase.snapshot(self)))
                self.t.start()
                time.sleep(0.1)  # the main loop reads mid-press
                return new

        b = SlowBurst(duration_seconds=6)
        assert phase.press(b) is True
        b.t.join()
        assert seen == [(b.generation, 1)]

    def test_a_failed_grab_in_the_main_loop_releases_its_pending_slot(self):
        calls = []
        hooks = {}
        kb = MagicMock()
        kb.on_press_key.side_effect = lambda key, cb: hooks.setdefault(key, cb)

        def grab(region):
            calls.append(1)
            return None

        sleeps = []

        def sleep(_):
            sleeps.append(1)
            if not calls and "b" in hooks and not hooks.get("pressed"):
                hooks["pressed"] = True
                hooks["b"](None)
            # The sleep cap turns a leaked slot into a failure instead of a hang.
            if len(calls) > agent.MAX_PENDING_CAPTURES + 10 or len(sleeps) > 2000:
                raise KeyboardInterrupt

        with patch("agent.load_config", return_value=make_config()), \
             patch("agent.is_calibrated", return_value=True), \
             patch("agent.keyboard", kb), \
             patch("agent.heartbeat_loop"), \
             patch("agent.reset_history"), \
             patch("agent.try_grab", grab), \
             patch("agent.CAPTURE_INTERVAL_WITHIN_BURST", 0), \
             patch("agent.time.sleep", sleep):
            agent.main()
        # A leaked slot per failed grab would saturate at MAX_PENDING_CAPTURES and stop grabbing.
        assert len(calls) > agent.MAX_PENDING_CAPTURES

    def test_b_does_nothing_while_the_game_is_not_valorant_but_esc_still_stops(self):
        hooks = {}
        kb = MagicMock()
        kb.on_press_key.side_effect = lambda key, cb: hooks.setdefault(key, cb)
        grabs = []
        sleeps = []

        def sleep(_):
            sleeps.append(1)
            if len(sleeps) == 1:
                hooks["b"](None)
                hooks["esc"](None)
            if len(sleeps) > 50:
                raise KeyboardInterrupt

        agent.current_game = "deadlock"
        with patch("agent.load_config", return_value=make_config()), \
             patch("agent.is_calibrated", return_value=True), \
             patch("agent.keyboard", kb), \
             patch("agent.heartbeat_loop"), \
             patch("agent.watch_loop"), \
             patch("agent.reset_history") as reset, \
             patch("agent.try_grab", lambda region: grabs.append(1)), \
             patch.object(agent.BurstTimer, "stop_capturing", return_value=False) as stop, \
             patch("agent.time.sleep", sleep):
            agent.main()
        assert grabs == []
        reset.assert_not_called()
        # Esc is not gated: a burst started under Valorant must still end after a switch.
        stop.assert_called_once()
