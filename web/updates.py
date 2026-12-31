"""In-app update controller for the modern web UI.

Reuses :mod:`app.updater` (the same check / download / verify / silent-install
logic as the classic Tk UI) and exposes a small state machine that the web UI
polls while an update is being downloaded and installed.

The controller never blocks the FastAPI event loop: ``check`` is a plain sync
call (FastAPI runs it in its threadpool), and ``start_install`` delegates the
long download/install work to :class:`app.updater.Updater`'s daemon thread.
"""
from __future__ import annotations

import sys
import threading
from typing import Optional

from app import __version__
from app.updater import (
    Asset,
    ReleaseInfo,
    Updater,
    fetch_latest_release,
    is_newer,
    select_asset,
)


class UpdateController:
    """Stateful wrapper around :class:`app.updater.Updater` for the web API."""

    def __init__(self, current_version: Optional[str] = None):
        self.current_version = current_version or __version__
        self._lock = threading.RLock()
        self._updater = Updater(current_version=self.current_version)
        self._release: Optional[ReleaseInfo] = None
        self._asset: Optional[Asset] = None
        self._state = {
            "phase": "idle",       # idle | available | up_to_date | downloading | installing | installed | error
            "current": self.current_version,
            "version": "",
            "asset": "",
            "size": 0,
            "notes": "",
            "percent": 0.0,
            "downloaded": 0,
            "total": 0,
            "error": "",
            "action": "",
        }

    # ── helpers ───────────────────────────────────────────────────────────
    def _snapshot(self) -> dict:
        with self._lock:
            data = dict(self._state)
        data["available"] = data["phase"] in ("available", "downloading", "installing", "installed")
        data["busy"] = data["phase"] in ("downloading", "installing") or self._updater.is_busy
        return data

    def _set(self, **changes) -> None:
        with self._lock:
            self._state.update(changes)

    # ── check ─────────────────────────────────────────────────────────────
    def check(self) -> dict:
        """Ask GitHub for the latest release (blocking network call)."""
        try:
            release = fetch_latest_release()
        except Exception as exc:  # noqa: BLE001 — never fail the API
            release = None
            error = str(exc)
        else:
            error = "Could not reach GitHub"

        if release is None:
            self._set(phase="error", error=error, version="", asset="", size=0,
                      notes="", percent=0.0, action="")
            return self._snapshot()

        if not is_newer(release.version, self.current_version):
            self._release = None
            self._asset = None
            self._set(phase="up_to_date", version=self.current_version, asset="",
                      size=0, notes="", percent=0.0, error="", action="")
            return self._snapshot()

        asset = select_asset(release.assets)
        if asset is None:
            self._release = None
            self._asset = None
            self._set(phase="error", version=release.version,
                      error=f"No installer asset for {sys.platform}",
                      asset="", size=0, notes="", percent=0.0, action="")
            return self._snapshot()

        self._release = release
        self._asset = asset
        self._set(phase="available", version=release.version, asset=asset.name,
                  size=int(asset.size or 0), notes=release.notes or "",
                  percent=0.0, error="", action="")
        return self._snapshot()

    # ── install ───────────────────────────────────────────────────────────
    def start_install(self) -> dict:
        """Begin downloading + installing the update (non-blocking)."""
        with self._lock:
            if self._updater.is_busy or self._state["phase"] in ("downloading", "installing"):
                return self._snapshot()
            if self._asset is None or self._release is None:
                raise ValueError("No update available — check for updates first")
            asset, release = self._asset, self._release
            self._state.update(phase="downloading", percent=0.0, downloaded=0,
                               total=int(asset.size or 0), error="", action="")
        self._updater.release = release
        self._updater.asset = asset
        if not self._updater.download_and_install(asset, release.version):
            self._set(phase="error", error="The updater is busy")
        return self._snapshot()

    # ── poll ──────────────────────────────────────────────────────────────
    def status(self) -> dict:
        """Return the current update state, draining queued updater events."""
        for ev in self._updater.drain():
            kind = ev.get("type")
            if kind == "update_progress":
                self._set(phase="downloading",
                          percent=round(float(ev.get("percent") or 0.0), 1),
                          downloaded=int(ev.get("downloaded") or 0),
                          total=int(ev.get("total") or 0))
            elif kind == "update_downloaded":
                self._set(phase="installing", percent=100.0)
            elif kind == "update_installing":
                self._set(phase="installing", percent=100.0)
            elif kind == "update_installed":
                self._set(phase="installed", percent=100.0,
                          action=str(ev.get("action") or "exit"), error="")
            elif kind == "update_error":
                self._set(phase="error", error=str(ev.get("error") or "Update failed"))
        return self._snapshot()

    # ── misc ──────────────────────────────────────────────────────────────
    def reset(self) -> None:
        """Return to the idle state (used by tests)."""
        with self._lock:
            self._release = None
            self._asset = None
            self._state.update(phase="idle", version="", asset="", size=0,
                               notes="", percent=0.0, downloaded=0, total=0,
                               error="", action="")


update_controller = UpdateController()
