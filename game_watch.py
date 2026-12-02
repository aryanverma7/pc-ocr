"""
Screen watching for the Mac Mini's bets (stream-backend game_ocr.py): GTA 6 and
Deadlock's VICTORY / DEFEAT.

GTA 6 is on the PS5, shown on this PC full screen by Veyra from the capture
card, so it can be screenshotted like Valorant; Deadlock runs on this PC
itself. Unlike the buy-menu bursts
there is no key to press: the Mac Mini says when to watch. Its heartbeat
answer carries `game_watch: true` while a bet that settles from the screen
is open (deaths, first try, wanted), and every frame's answer carries
`watch`, so watching stops the moment the bet is settled. Otherwise this
captures nothing at all.

While watching it sends the middle band of the screen, where WASTED /
BUSTED / Failed / Mission passed appear, about once a second - one frame in
flight at a time, so a slow Mac Mini lowers the rate rather than building
a queue.

agent_config.json (all optional):
    "game_region": {"left", "top", "width", "height"}   default: the middle band of the main screen
    "game_frames_per_second": 1
"""
import io
import threading
import time

import requests
from PIL import ImageGrab

DEFAULT_FPS = 1.0
MAX_SEND_WIDTH = 1280
IDLE_POLL_SECONDS = 1.0
# Sends in a row that get no answer before giving up; the next heartbeat
# that says game_watch switches it back on.
MAX_FAILED_SENDS = 10


class GameWatch:
    """Whether the Mac Mini currently wants frames. Set from heartbeat and frame answers, read by the loop."""

    def __init__(self):
        self._wanted = threading.Event()

    def update(self, wanted) -> "bool | None":
        """Takes a game_watch / watch value from an answer; returns the change (True/False) or None."""
        if not isinstance(wanted, bool):
            return None
        was = self._wanted.is_set()
        if wanted:
            self._wanted.set()
        else:
            self._wanted.clear()
        return None if was == wanted else wanted

    @property
    def wanted(self) -> bool:
        return self._wanted.is_set()


def default_region(screen_width: int, screen_height: int) -> dict:
    """The middle of the screen: 70% of the width, the band from 30% to 70% of the height."""
    return {
        "left": int(screen_width * 0.15),
        "top": int(screen_height * 0.30),
        "width": int(screen_width * 0.70),
        "height": int(screen_height * 0.40),
    }


def frame_bytes(image) -> bytes:
    """Shrinks a capture to at most MAX_SEND_WIDTH wide and encodes it as JPEG (small, and plenty for big text)."""
    if image.width > MAX_SEND_WIDTH:
        image = image.resize((MAX_SEND_WIDTH, max(1, int(image.height * MAX_SEND_WIDTH / image.width))))
    out = io.BytesIO()
    image.convert("RGB").save(out, "JPEG", quality=85)
    return out.getvalue()


def region_for(config: dict, grab=ImageGrab.grab) -> dict:
    region = config.get("game_region")
    if isinstance(region, dict) and all(k in region for k in ("left", "top", "width", "height")):
        return region
    screen = grab()
    return default_region(*screen.size)


def grab_frame(region: dict, grab=ImageGrab.grab):
    left, top = region["left"], region["top"]
    return grab(bbox=(left, top, left + region["width"], top + region["height"]))


def send_frame(config: dict, data: bytes, url: str, post=requests.post) -> "dict | None":
    try:
        response = post(url, data=data, headers={"X-Agent-Secret": config["agent_secret"],
                                                 "Content-Type": "image/jpeg"}, timeout=15)
    except requests.exceptions.RequestException:
        return None
    try:
        body = response.json()
    except ValueError:
        body = {}
    body["_status"] = response.status_code
    return body


def watch_loop(config: dict, watch: GameWatch, stop_event, url: str,
               grab=ImageGrab.grab, post=requests.post, sleep=time.sleep, clock=time.monotonic) -> None:
    """Captures and sends while the Mac Mini wants frames; idles otherwise. Prints only on changes."""
    try:
        fps = max(0.2, min(5.0, float(config.get("game_frames_per_second", DEFAULT_FPS))))
    except (TypeError, ValueError):
        fps = DEFAULT_FPS
    interval = 1.0 / fps
    region = None
    failed = 0
    while not stop_event.is_set():
        if not watch.wanted:
            region = None
            failed = 0
            sleep(IDLE_POLL_SECONDS)
            continue
        started = clock()
        try:
            if region is None:
                region = region_for(config, grab)
                print(f"Screen watch: on - reading the screen at {region} about {fps:g}x a second.")
            image = grab_frame(region, grab)
        except OSError:
            image = None  # Windows refused the screen (UAC prompt, lock screen); try the next tick
        if image is not None:
            answer = send_frame(config, frame_bytes(image), url, post)
            failed = 0 if answer is not None else failed + 1
            if failed >= MAX_FAILED_SENDS:
                watch.update(False)
                failed = 0
                print("Screen watch: off - the Mac Mini isn't answering (on again with the next heartbeat).")
            if answer is not None:
                event = answer.get("event")
                if event and not answer.get("repeat"):
                    acted = answer.get("acted")
                    print(f"Screen watch: saw {str(event).upper()}" + (" - bet updated" if acted else " (logged)"))
                if answer.get("_status") in (401, 409, 404) or watch.update(answer.get("watch")) is False:
                    if answer.get("_status") == 401:
                        print("Screen watch: 401 - agent_secret doesn't match the Mac Mini's ocr_agent_secret.")
                    watch.update(False)
                    print("Screen watch: off.")
        sleep(max(0.0, interval - (clock() - started)))
