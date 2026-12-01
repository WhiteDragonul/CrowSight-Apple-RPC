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
    "start_with_windows": True,  # toggled from the tray menu
}

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

HEARTBEAT_SECONDS = 15  # Discord allows ~5 activity updates per 20 s; this stays well under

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


_mutex_handle = None  # keep alive for the process lifetime


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def _launch_command() -> str:
    """Command Windows runs at login: the exe when frozen, otherwise pythonw on this script."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return f'"{pythonw}" "{Path(__file__).resolve()}"'


def set_autostart(enabled: bool) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, _launch_command())
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def is_autostart_enabled() -> bool:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, APP_NAME)
            return True
    except FileNotFoundError:
        return False


def single_instance() -> bool:
    """Named mutex so only one copy runs. Returns False if already running."""
    global _mutex_handle
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _mutex_handle = kernel32.CreateMutexW(None, False, f"Global\\{APP_NAME}")
    # Read the error code right after the call; a stale value from earlier calls caused false positives.
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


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


def clean_artist(raw: str) -> str:
    """SMTC sometimes returns 'Artist — ALBUM - Single'; keep only the artist part."""
    return raw.split(" — ")[0].split(" - ")[0].strip()


_meta_cache: dict = {}


def lookup_track(artist: str, title: str) -> dict:
    """Clean artist, album name and artwork from the public iTunes Search API (cached per track)."""
    key = (artist, title)
    if key in _meta_cache:
        return _meta_cache[key]
    meta = {"artist": None, "album": None, "artwork": None}
    try:
        r = requests.get(
            "https://itunes.apple.com/search",
            params={"term": f"{artist} {title}", "entity": "song", "limit": 1},
            timeout=5,
        )
        results = r.json().get("results") or []
        if results:
            hit = results[0]
            meta = {
                "artist": hit.get("artistName"),
                "album": hit.get("collectionName"),
                "artwork": (hit.get("artworkUrl100") or "").replace("100x100bb", "512x512bb") or None,
            }
    except Exception:
        log.warning("track lookup failed", exc_info=True)
    _meta_cache[key] = meta
    return meta


def _pad(text: str) -> str:
    text = text[:128]
    return text if len(text) >= 2 else text.ljust(2)


class DiscordPresence:
    def __init__(self, client_id: str):
        self.client_id = client_id
        self.rpc = None
        self.shown_key = None  # what is currently published
        self.shown_start = None
        self.shown_at = 0.0  # last successful send, for the heartbeat

    def _connect(self) -> bool:
        if self.rpc is not None:
            return True
        try:
            self.rpc = Presence(self.client_id)
            self.rpc.connect()
            return True
        except Exception:
            self.rpc = None  # Discord not running yet; retry next poll
            log.warning("Discord connect failed", exc_info=True)
            return False

    def _set_activity(self, activity: dict):
        # pypresence's update() can't send the "type" field, so send SET_ACTIVITY directly.
        self.rpc.send_data(1, {
            "cmd": "SET_ACTIVITY",
            "args": {"pid": os.getpid(), "activity": activity},
            "nonce": str(time.time()),
        })
        response = self.rpc.loop.run_until_complete(self.rpc.read_output())
        if response.get("evt") == "ERROR":
            raise RuntimeError(f"Discord rejected activity: {response}")

    def show(self, track: dict, art_url):
        start = time.time() - track["position"]
        key = (track["title"], track["artist"], track["album"])
        # Re-publish on track change, a real seek (> 5 s drift), or a heartbeat every 15 s.
        # The heartbeat matters: if Discord restarted, the pipe is dead and only a write detects it.
        fresh = time.time() - self.shown_at < HEARTBEAT_SECONDS
        if key == self.shown_key and self.shown_start is not None and abs(start - self.shown_start) < 5 and fresh:
            return
        if not self._connect():
            return
        timestamps = {"start": int(start)}
        if track["duration"] > 0:
            timestamps["end"] = int(start + track["duration"])
        activity = {
            "type": 2,  # LISTENING -> "Listening to <app name>"
            "details": _pad(track["title"]),
            "state": _pad(f"by {track['artist']}" if track["artist"] else "Apple Music"),
            "timestamps": timestamps,
        }
        if art_url:
            activity["assets"] = {
                "large_image": art_url,
                "large_text": _pad(track["album"] or track["title"]),
            }
        try:
            self._set_activity(activity)
            self.shown_key, self.shown_start, self.shown_at = key, start, time.time()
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
            self.rpc = None  # pipe is dead; the next track will reconnect
        self.shown_key = None
        self.shown_start = None
        self.shown_at = 0.0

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
                    artist = clean_artist(track["artist"])
                    meta = lookup_track(artist, track["title"])
                    track["artist"] = meta["artist"] or artist
                    track["album"] = track["album"] or meta["album"] or ""
                    art = meta["artwork"] if cfg["use_artwork"] else None
                    # pypresence runs its own event loop internally, so call it from a thread,
                    # not from inside this running asyncio loop (that silently broke the connection).
                    await asyncio.to_thread(presence.show, track, art)
                else:
                    await asyncio.to_thread(presence.clear)
            except Exception:
                log.exception("poll failed")
            await asyncio.sleep(cfg["poll_seconds"])
    finally:
        await asyncio.to_thread(presence.close)


def make_icon_image() -> Image.Image:
    # Bundled logo (PyInstaller unpacks data files into _MEIPASS); fall back to a drawn dot.
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    logo = base / "assets" / "icon.png"
    if logo.exists():
        return Image.open(logo).convert("RGBA").resize((64, 64), Image.LANCZOS)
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
    try:
        set_autostart(cfg["start_with_windows"])
    except Exception:
        log.warning("could not update Windows startup entry", exc_info=True)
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

    def toggle_autostart(icon, item):
        enabled = not is_autostart_enabled()
        set_autostart(enabled)
        cfg["start_with_windows"] = enabled
        save_config(cfg)

    def quit_app(icon, item):
        stop.set()
        icon.stop()

    icon = pystray.Icon(
        APP_NAME,
        make_icon_image(),
        APP_NAME,
        menu=pystray.Menu(
            pystray.MenuItem(
                "Start with Windows",
                toggle_autostart,
                checked=lambda item: is_autostart_enabled(),
            ),
            pystray.MenuItem("Open config", open_config),
            pystray.MenuItem("Quit", quit_app),
        ),
    )
    icon.run()  # blocks until Quit


if __name__ == "__main__":
    main()
