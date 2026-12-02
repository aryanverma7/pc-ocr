import threading
from unittest.mock import MagicMock

from PIL import Image

import game_watch
from game_watch import GameWatch, default_region, frame_bytes, watch_loop

CONFIG = {"agent_secret": "s3cret", "backend_url": "https://x/api/ocr/credit-report"}
URL = "https://x/api/ocr/game-frame"


def test_default_region_is_the_middle_band():
    assert default_region(2560, 1440) == {"left": 384, "top": 432, "width": 1792, "height": 576}


def test_frames_are_shrunk_and_jpeg():
    data = frame_bytes(Image.new("RGB", (1792, 576)))
    assert data[:2] == b"\xff\xd8"
    from io import BytesIO
    assert Image.open(BytesIO(data)).width == 1280


def test_watch_reports_only_changes():
    w = GameWatch()
    assert w.update(True) is True and w.wanted
    assert w.update(True) is None
    assert w.update("yes") is None and w.wanted
    assert w.update(False) is False and not w.wanted


def run_loop(answers, wanted=True, ticks=3, config=CONFIG):
    """Runs watch_loop for a few ticks against scripted backend answers."""
    w = GameWatch()
    w.update(wanted)
    stop = threading.Event()
    calls = []
    grabs = []

    def grab(bbox=None):
        grabs.append(bbox)
        return Image.new("RGB", (2560, 1440) if bbox is None else (bbox[2] - bbox[0], bbox[3] - bbox[1]))

    def post(url, data=None, headers=None, timeout=None):
        calls.append((url, headers))
        body = answers[min(len(calls) - 1, len(answers) - 1)]
        return MagicMock(status_code=body.pop("_status", 200), json=lambda b=body: dict(b))

    count = [0]

    def sleep(_):
        count[0] += 1
        if count[0] >= ticks:
            stop.set()

    watch_loop(config, w, stop, URL, grab=grab, post=post, sleep=sleep, clock=lambda: 0.0)
    return w, calls, grabs


def test_sends_frames_with_the_secret_while_wanted():
    w, calls, grabs = run_loop([{"event": None, "watch": True}])
    assert len(calls) == 3 and calls[0][0] == URL and calls[0][1]["X-Agent-Secret"] == "s3cret"
    assert grabs[0] is None  # the one full grab to size the default region
    assert grabs[1] == (384, 432, 384 + 1792, 432 + 576)


def test_stops_when_the_bet_is_settled():
    w, calls, _ = run_loop([{"event": "failed", "acted": True, "watch": False}], ticks=4)
    assert len(calls) == 1 and not w.wanted


def test_captures_nothing_when_not_wanted():
    _, calls, grabs = run_loop([{}], wanted=False)
    assert calls == [] and grabs == []


def test_wrong_secret_stops_watching():
    w, calls, _ = run_loop([{"_status": 401, "error": "bad"}], ticks=4)
    assert len(calls) == 1 and not w.wanted


def test_configured_region_is_used_as_is():
    region = {"left": 1, "top": 2, "width": 30, "height": 40}
    _, _, grabs = run_loop([{"watch": True}], config={**CONFIG, "game_region": region}, ticks=1)
    assert grabs == [(1, 2, 31, 42)]


def test_gives_up_when_the_mac_mini_stops_answering():
    import requests
    from game_watch import MAX_FAILED_SENDS
    w = GameWatch()
    w.update(True)
    stop = threading.Event()
    calls = []

    def post(*a, **k):
        calls.append(1)
        raise requests.exceptions.ConnectionError()

    ticks = [0]

    def sleep(_):
        ticks[0] += 1
        if ticks[0] >= MAX_FAILED_SENDS + 3:
            stop.set()

    watch_loop(CONFIG, w, stop, URL, grab=lambda bbox=None: Image.new("RGB", (100, 100)),
               post=post, sleep=sleep, clock=lambda: 0.0)
    assert len(calls) == MAX_FAILED_SENDS and not w.wanted
