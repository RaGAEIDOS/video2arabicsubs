"""Modern desktop shell: the FastAPI web UI rendered in a native window.

The Tkinter UI (``app.gui``) was replaced as the default desktop experience
by a pywebview window that hosts the local FastAPI app (``web.main:app``).
That gives the desktop build the same polished, responsive interface as the
web app — no canvas-drawn widgets, no flicker — while still working fully
offline and storing jobs on the local machine.

* The FastAPI server runs on ``127.0.0.1`` on a free port in a daemon thread.
* pywebview renders it with the OS-native engine (WebView2 on Windows).
* A tiny JS bridge adds native folder-picker / save-dialog support so
  downloads from the UI land wherever the user chooses.

If pywebview (or the WebView2 runtime) is unavailable, :func:`run_webview_app`
raises and ``main.py`` falls back to the legacy Tkinter UI.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Optional

APP_TITLE = "Video2ArabicSubs"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _webview2_installed() -> bool:
    """True when the Edge WebView2 runtime is present (Windows only)."""
    if os.name != "nt":
        return True
    try:
        import winreg
    except ImportError:  # pragma: no cover — non-Windows fallback
        return True
    guid = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    locations = [
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{guid}"),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"),
        (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{guid}"),
    ]
    for root, subkey in locations:
        try:
            with winreg.OpenKey(root, subkey) as key:
                version, _ = winreg.QueryValueEx(key, "pv")
                if version and str(version) != "0.0.0.0":
                    return True
        except OSError:
            continue
    return False


def _storage_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    path = root / APP_TITLE / "webview"
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        path = Path.home() / ".video2arabicsubs-webview"
        path.mkdir(parents=True, exist_ok=True)
    return path


class DesktopApi:
    """Functions exposed to the web UI as ``window.pywebview.api.*``."""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.window = None

    # ── helpers ───────────────────────────────────────────────────────
    @staticmethod
    def _first_path(result) -> str:
        if not result:
            return ""
        if isinstance(result, (list, tuple)):
            return str(result[0]) if result else ""
        return str(result)

    # ── exposed API ───────────────────────────────────────────────────
    def choose_folder(self) -> str:
        """Native folder picker for the 'save to folder' field."""
        import webview

        try:
            result = self.window.create_file_dialog(webview.FOLDER_DIALOG)
        except Exception:  # noqa: BLE001
            return ""
        return self._first_path(result)

    def save_file(self, path: str, filename: str = "") -> str:
        """Download a server URL to a user-chosen file via a Save dialog.

        ``path`` is a same-origin path like ``/api/download/<job>?format=srt``.
        Returns the saved path (empty string when the user cancels).
        """
        import webview

        rel = str(path or "").strip()
        if not rel.startswith("/"):
            return ""
        safe_name = os.path.basename(str(filename or "").strip()) or "subtitle.srt"
        try:
            result = self.window.create_file_dialog(
                webview.SAVE_DIALOG, save_filename=safe_name
            )
        except Exception:  # noqa: BLE001
            return ""
        dest = self._first_path(result)
        if not dest:
            return ""
        try:
            req = urllib.request.Request(
                self.base_url + rel,
                headers={"User-Agent": f"{APP_TITLE} desktop"},
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = resp.read()
            with open(dest, "wb") as handle:
                handle.write(data)
        except Exception:  # noqa: BLE001
            return ""
        return dest

    def open_folder(self, path: str = "") -> bool:
        """Open a folder in the OS file manager (defaults to Downloads)."""
        target = str(path or "").strip()
        if not target:
            target = str(Path.home() / "Downloads")
        if not os.path.isdir(target):
            return False
        try:
            if os.name == "nt":
                os.startfile(target)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", target])
            else:
                subprocess.Popen(["xdg-open", target])
            return True
        except Exception:  # noqa: BLE001
            return False

    def quit_app(self) -> bool:
        """Close the desktop window cleanly (used after installing an update).

        The Windows installer helper waits for this process to exit before
        replacing the files, so the JS API returns first and the window is
        destroyed shortly after.
        """
        if self.window is None:
            return False
        threading.Timer(0.4, self.window.destroy).start()
        return True

    def open_url(self, url: str) -> bool:
        """Open an external http(s) link in the user's default browser."""
        import webbrowser

        target = str(url or "").strip()
        if not target.startswith(("http://", "https://")):
            return False
        try:
            return bool(webbrowser.open(target))
        except Exception:  # noqa: BLE001
            return False


def _start_server(port: int, timeout: float = 30.0):
    """Launch the FastAPI app with uvicorn in a daemon thread."""
    import uvicorn

    from web.main import app as fastapi_app

    config = uvicorn.Config(
        fastapi_app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True, name="v2a-web-server")
    thread.start()

    deadline = time.time() + timeout
    while time.time() < deadline:
        if server.started:
            break
        if not thread.is_alive():
            raise RuntimeError("The local web server failed to start")
        time.sleep(0.05)
    else:
        raise RuntimeError("The local web server timed out while starting")
    return server


def _ensure_writable_data_dir() -> None:
    """Keep job data in a writable per-user folder when frozen.

    In a PyInstaller build the bundled ``web/data`` directory lives under the
    install location (often read-only for normal users) and is wiped on every
    update, so redirect the web backend to ``%LOCALAPPDATA%``.
    """
    if os.environ.get("V2A_DATA_DIR"):
        return
    if not getattr(sys, "frozen", False):
        return
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    data_dir = root / APP_TITLE / "data"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        os.environ["V2A_DATA_DIR"] = str(data_dir)
    except OSError:
        pass


def run_webview_app(lang: Optional[str] = None) -> int:
    """Open the desktop window; raises if pywebview cannot be used."""
    import webview

    if not _webview2_installed():
        raise RuntimeError("Microsoft Edge WebView2 runtime is not installed")

    _ensure_writable_data_dir()

    port = _free_port()
    server = _start_server(port)
    base_url = f"http://127.0.0.1:{port}"
    url = base_url + "/"
    if lang in ("ar", "en"):
        url += f"?lang={lang}"

    api = DesktopApi(base_url)
    window = webview.create_window(
        APP_TITLE,
        url,
        js_api=api,
        width=1320,
        height=900,
        min_size=(980, 660),
        background_color="#020617",
        text_select=True,
    )
    api.window = window
    try:
        webview.start(
            gui="edgechromium" if os.name == "nt" else None,
            debug=False,
            private_mode=False,
            storage_path=str(_storage_dir()),
        )
    finally:
        try:
            server.should_exit = True
        except Exception:  # noqa: BLE001
            pass
    return 0
