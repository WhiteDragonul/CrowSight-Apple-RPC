"""Apple Music -> Discord Rich Presence, tray-only, no window.

Reads the Windows media session (SMTC) and only publishes presence while
Apple Music is actually playing. Nothing is shown except a tray icon with Quit.
"""

import asyncio
import ctypes
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import pystray
import requests
from PIL import Image, ImageDraw
from pypresence import Presence
from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as SessionManager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
)

APP_NAME = "AppleMusicRPC"
APP_DIR = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "log.txt"

DEFAULT_CONFIG = {
    "client_id": "",          # Discord application ID (see README)
    "poll_seconds": 3,
    "use_artwork": True,      # album art from the public iTunes Search API
}

log = logging.getLogger(APP_NAME)


def load_config() -> dict:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))  # tolerates BOM from PowerShell
    except Exception:
        log.exception("config.json is invalid, using defaults")
        data = {}
    return {**DEFAULT_CONFIG, **data}


def single_instance() -> bool:
    """Named mutex so only one copy runs. Returns False if already running."""
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, f"Global\\{APP_NAME}")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def _secs(value) -> float:
    if value is None:
        return 0.0
    if hasattr(value, "total_seconds"):
        return value.total_seconds()
    return float(value) / 1e7  # raw WinRT ticks (100 ns)


def is_apple_music(app_id: str) -> bool:
    a = (app_id or "").lower()
    return "applemusic" in a or "itunes" in a


async def read_apple_music(manager):
    """Return the Apple Music session state, or None if it has no session."""
    for session in manager.get_sessions():
        if not is_apple_music(session.source_app_user_model_id):
            continue
        props = await session.try_get_media_properties_async()
        info = session.get_playback_info()
        timeline = session.get_timeline_properties()
        return {
            "title": props.title or "",
            "artist": props.artist or "",
            "album": props.album_title or "",
            "playing": info.playback_status == PlaybackStatus.PLAYING,
            "position": _secs(timeline.position),
            "duration": _secs(timeline.end_time) - _secs(timeline.start_time),
        }
    return None


_art_cache: dict = {}


def artwork_for(artist: str, album: str, title: str):
    if not artist and not album:
        return None
    key = (artist, album or title)
    if key in _art_cache:
        return _art_cache[key]
    url = None
    try:
        r = requests.get(
            "https://itunes.apple.com/search",
            params={"term": f"{artist} {album or title}", "entity": "album", "limit": 1},
            timeout=5,
        )
        results = r.json().get("results") or []
        if results:
            url = results[0].get("artworkUrl100", "").replace("100x100bb", "512x512bb") or None
    except Exception:
        log.warning("artwork lookup failed", exc_info=True)
    _art_cache[key] = url
    return url


def _pad(text: str) -> str:
    text = text[:128]
    return text if len(text) >= 2 else text.ljust(2)


class DiscordPresence:
    def __init__(self, client_id: str):
        self.client_id = client_id
        self.rpc = None
        self.shown_key = None  # what is currently published
        self.shown_start = None

    def _connect(self) -> bool:
        if self.rpc is not None:
            return True
        try:
            self.rpc = Presence(self.client_id)
            self.rpc.connect()
            return True
        except Exception:
            self.rpc = None  # Discord not running yet; retry next poll
            return False

    def show(self, track: dict, art_url):
        start = time.time() - track["position"]
        key = (track["title"], track["artist"], track["album"])
        # Re-publish only on track change or a real seek (> 5 s drift).
        if key == self.shown_key and self.shown_start is not None and abs(start - self.shown_start) < 5:
            return
        if not self._connect():
            return
        kwargs = {
            "details": _pad(track["title"]),
            "state": _pad(f"by {track['artist']}" if track["artist"] else "Apple Music"),
            "start": int(start),
        }
        if track["duration"] > 0:
            kwargs["end"] = int(start + track["duration"])
        if art_url:
            kwargs["large_image"] = art_url
            kwargs["large_text"] = _pad(track["album"] or track["title"])
        try:
            self.rpc.update(**kwargs)
            self.shown_key, self.shown_start = key, start
        except Exception:
            log.warning("presence update failed, will reconnect", exc_info=True)
            self.close()

    def clear(self):
        if self.shown_key is None:
            return
        try:
            if self.rpc:
                self.rpc.clear()
        except Exception:
            pass
        self.shown_key = None
        self.shown_start = None

    def close(self):
        self.clear()
        try:
            if self.rpc:
                self.rpc.close()
        except Exception:
            pass
        self.rpc = None


async def worker(stop: threading.Event, cfg: dict):
    if not cfg["client_id"]:
        log.error("client_id is empty in %s, presence disabled", CONFIG_PATH)
        return
    manager = await SessionManager.request_async()
    presence = DiscordPresence(cfg["client_id"])
    try:
        while not stop.is_set():
            try:
                track = await read_apple_music(manager)
                if track and track["playing"] and track["title"]:
                    art = artwork_for(track["artist"], track["album"], track["title"]) if cfg["use_artwork"] else None
                    presence.show(track, art)
                else:
                    presence.clear()
            except Exception:
                log.exception("poll failed")
            await asyncio.sleep(cfg["poll_seconds"])
    finally:
        presence.close()


def make_icon_image() -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=(250, 45, 72, 255))
    d.ellipse((24, 24, 40, 40), fill=(255, 255, 255, 255))
    return img


def main():
    logging.basicConfig(
        filename=LOG_PATH,
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if not single_instance():
        return
    cfg = load_config()
    stop = threading.Event()

    def thread_main():
        try:
            asyncio.run(worker(stop, cfg))
        except Exception:
            log.exception("worker crashed")

    t = threading.Thread(target=thread_main, daemon=True)
    t.start()

    def open_config(icon, item):
        os.startfile(CONFIG_PATH)

    def quit_app(icon, item):
        stop.set()
        icon.stop()

    icon = pystray.Icon(
        APP_NAME,
        make_icon_image(),
        APP_NAME,
        menu=pystray.Menu(
            pystray.MenuItem("Open config", open_config),
            pystray.MenuItem("Quit", quit_app),
        ),
    )
    icon.run()  # blocks until Quit


if __name__ == "__main__":
    main()
