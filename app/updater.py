"""M17 macro — in-app self updater (check, download, install, restart).

Dependency-free (stdlib only) so it works inside the frozen Windows build and
the Linux launcher alike.

How it works
------------
1. :func:`fetch_latest_release` asks the GitHub Releases API for the latest
   tag **and** its assets. When the API is rate-limited (403) it falls back
   to the ``/releases/latest`` redirect to learn the version and builds the
   asset download URLs from the known release naming scheme.
2. :func:`select_asset` picks the right file for the current platform
   (``Video2ArabicSubs-Setup-<v>.exe`` on Windows, the ``.deb`` for an
   apt/``/opt/v2as`` install or the portable ``.run`` otherwise).
3. :func:`download_file` streams the asset to a temp folder with progress
   callbacks and verifies the SHA-256 digest when GitHub provides one.
4. :func:`install_update` installs silently:
   * **Windows** — spawns a detached PowerShell helper that waits for the
     current process to exit, runs the NSIS installer with ``/S`` (UAC via
     ``-Verb RunAs``), then relaunches the app.
   * **Linux (deb)** — ``pkexec apt-get install -y <deb>`` then restarts.
   * **Linux (run)** — ``bash <run> --no-start`` (user-local, no root) then
     launches the freshly extracted launcher.

The :class:`Updater` class runs all blocking work on a daemon thread and
reports structured events through a ``queue.Queue`` — the GUI ticker drains
it, so the Tk main loop never blocks.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from app import __version__

OWNER = "RaGAEIDOS"
REPO = "video2arabicsubs"
RELEASES_URL = f"https://github.com/{OWNER}/{REPO}/releases"
API_LATEST_URL = f"https://api.github.com/repos/{OWNER}/{REPO}/releases/latest"
LATEST_REDIRECT_URL = f"{RELEASES_URL}/latest"
DOWNLOAD_URL = f"{RELEASES_URL}/download/{{tag}}/{{name}}"
USER_AGENT = f"Video2ArabicSubs-Updater/{__version__}"

#: Default HTTP timeout (seconds) — short so the UI never waits long.
HTTP_TIMEOUT = 8

#: How often the download progress callback may fire (seconds).
PROGRESS_INTERVAL = 0.12

#: Installer argument used for a silent NSIS install.
WINDOWS_SILENT_ARG = "/S"


# ── versions ──────────────────────────────────────────────────────────────
def parse_version(text: str) -> tuple:
    """``"v0.4.2"`` → ``(0, 4, 2)``; ignores pre-release suffixes."""
    core = re.split(r"[-+]", str(text or ""), maxsplit=1)[0]
    nums = re.findall(r"\d+", core)
    return tuple(int(n) for n in nums) if nums else (0,)


def is_newer(latest: str, current: str) -> bool:
    """True when ``latest`` is strictly newer than ``current``."""
    a, b = parse_version(latest), parse_version(current)
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


# ── release model ─────────────────────────────────────────────────────────
@dataclass
class Asset:
    name: str
    url: str
    size: int = 0
    digest: str = ""          # GitHub's "sha256:<hex>" (may be empty)


@dataclass
class ReleaseInfo:
    version: str
    tag: str
    notes: str = ""
    assets: List[Asset] = field(default_factory=list)


# ── platform helpers ──────────────────────────────────────────────────────
def _is_windows(system: Optional[str] = None) -> bool:
    return (system or sys.platform).startswith("win")


def _is_linux(system: Optional[str] = None) -> bool:
    s = system or sys.platform
    return s.startswith("linux")


def asset_candidates(version: str, system: Optional[str] = None,
                     machine: Optional[str] = None) -> List[str]:
    """Known release asset file names, most-preferred first."""
    import platform as _platform

    machine = (machine or _platform.machine() or "").lower()
    if _is_windows(system):
        return [f"Video2ArabicSubs-Setup-{version}.exe"]
    if _is_linux(system):
        arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64",
                "arm64": "arm64"}.get(machine, "amd64")
        run_arch = "x86_64" if arch == "amd64" else "aarch64"
        names = [f"v2as_{version}_{arch}.deb",
                 f"v2as-{version}-linux-{run_arch}.run"]
        # Installed through the .deb package (/opt/v2as) or apt available?
        if _prefers_deb(system):
            return names
        return list(reversed(names))
    # macOS / other: nothing published
    return []


def _portable_install_present() -> bool:
    try:
        base = os.path.join(os.path.expanduser("~"), ".local", "share")
        if not os.path.isdir(base):
            return False
        return any(n.startswith("v2as-") for n in os.listdir(base))
    except OSError:
        return False


def _prefers_deb(system: Optional[str] = None) -> bool:
    """True when the app was installed through the Debian package."""
    if not _is_linux(system):
        return False
    if os.path.isdir("/opt/v2as"):
        return True
    if _portable_install_present():
        return False
    return bool(shutil.which("apt-get") and shutil.which("pkexec"))


def select_asset(assets: List[Asset], system: Optional[str] = None,
                 machine: Optional[str] = None) -> Optional[Asset]:
    """Pick the best asset for this platform, or ``None`` if unavailable."""
    if not assets:
        return None
    system = system or sys.platform
    if _is_windows(system):
        for a in assets:
            n = a.name.lower()
            if n.endswith(".exe") and "setup" in n:
                return a
        for a in assets:
            if a.name.lower().endswith(".exe"):
                return a
        return None
    if _is_linux(system):
        want_deb = _prefers_deb(system)
        order = ("deb", "run") if want_deb else ("run", "deb")
        for kind in order:
            for a in assets:
                n = a.name.lower()
                if kind == "deb" and n.endswith(".deb"):
                    return a
                if kind == "run" and n.endswith(".run"):
                    return a
        return None
    return None


# ── network ───────────────────────────────────────────────────────────────
def _headers() -> dict:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json, application/octet-stream;q=0.9, */*;q=0.1",
    }


def _fallback_assets(version: str) -> List[Asset]:
    """Build direct asset URLs from the release naming convention."""
    tag = f"v{version}" if not str(version).startswith("v") else str(version)
    ver = tag.lstrip("v")
    names = [
        f"Video2ArabicSubs-Setup-{ver}.exe",
        f"v2as_{ver}_amd64.deb",
        f"v2as-{ver}-linux-x86_64.run",
    ]
    return [Asset(name=n, url=DOWNLOAD_URL.format(tag=tag, name=n)) for n in names]


def _version_from_redirect(timeout: float = HTTP_TIMEOUT) -> Optional[str]:
    """Ask ``/releases/latest`` where it redirects; return ``"0.4.3"``."""
    req = urllib.request.Request(LATEST_REDIRECT_URL, headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl() or ""
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"/releases/tag/v?([0-9][0-9A-Za-z.\-]*)", final_url)
    return m.group(1) if m else None


def fetch_latest_release(timeout: float = HTTP_TIMEOUT) -> Optional[ReleaseInfo]:
    """Return the latest published release, or ``None`` if unreachable."""
    req = urllib.request.Request(API_LATEST_URL, headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = str(data.get("tag_name") or "")
        version = str(data.get("name") or tag).strip()
        m = re.search(r"(\d+(?:\.\d+)+)", version) or re.search(r"(\d+(?:\.\d+)+)", tag)
        if not m:
            return None
        version = m.group(1)
        assets = []
        for item in data.get("assets") or []:
            name = str(item.get("name") or "")
            url = str(item.get("browser_download_url") or "")
            if not name or not url:
                continue
            assets.append(Asset(
                name=name,
                url=url,
                size=int(item.get("size") or 0),
                digest=str(item.get("digest") or ""),
            ))
        return ReleaseInfo(version=version, tag=tag or f"v{version}",
                           notes=str(data.get("body") or ""), assets=assets)
    except Exception:  # noqa: BLE001 — API rate-limit / offline: try redirect
        pass

    version = _version_from_redirect(timeout=timeout)
    if not version:
        return None
    m = re.search(r"(\d+(?:\.\d+)+)", version)
    version = m.group(1) if m else version
    return ReleaseInfo(version=version, tag=f"v{version}", notes="",
                       assets=_fallback_assets(version))


# ── download ──────────────────────────────────────────────────────────────
def _normalize_digest(digest: str) -> str:
    d = (digest or "").strip().lower()
    if d.startswith("sha256:"):
        d = d[len("sha256:"):]
    return d


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_filename(name: str) -> str:
    """Strip any directory components / unsafe characters from a name."""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    return re.sub(r"[^A-Za-z0-9._\-+]", "_", base) or "update.bin"


def download_file(
    url: str,
    dest: str,
    progress: Optional[Callable[[int, int], None]] = None,
    timeout: float = 30.0,
    expected_sha256: str = "",
    chunk_size: int = 64 * 1024,
) -> str:
    """Stream ``url`` to ``dest`` (atomic via ``.part``), verify digest."""
    parent = os.path.dirname(os.path.abspath(dest))
    if parent:
        os.makedirs(parent, exist_ok=True)
    part = dest + ".part"
    req = urllib.request.Request(url, headers=_headers())
    hasher = hashlib.sha256()
    done = 0
    last_cb = 0.0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(part, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            if progress:
                progress(0, total)
                last_cb = time.monotonic()
            while True:
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
                hasher.update(chunk)
                done += len(chunk)
                if progress:
                    now = time.monotonic()
                    if now - last_cb >= PROGRESS_INTERVAL:
                        last_cb = now
                        progress(done, total or done)
        expected = _normalize_digest(expected_sha256)
        if expected:
            actual = hasher.hexdigest()
            if actual != expected:
                raise ValueError(f"SHA-256 mismatch (expected {expected[:12]}…, got {actual[:12]}…)")
        os.replace(part, dest)
        if progress:
            progress(done, done)
        return dest
    except Exception:
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        raise


# ── install ───────────────────────────────────────────────────────────────
def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def windows_helper_script(pid: int, installer: str, relaunch_exe: str) -> str:
    """PowerShell script that waits for us to exit, installs silently, relaunches."""
    return (
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        f"$processId = {int(pid)}\n"
        f"$installer = {_ps_quote(installer)}\n"
        f"$exe = {_ps_quote(relaunch_exe)}\n"
        "try { Wait-Process -Id $processId -Timeout 180 -ErrorAction SilentlyContinue } catch {}\n"
        "Start-Sleep -Milliseconds 800\n"
        f"try {{ Start-Process -FilePath $installer -ArgumentList '{WINDOWS_SILENT_ARG}' "
        "-Verb RunAs -Wait -ErrorAction SilentlyContinue } catch {}\n"
        "if (Test-Path -LiteralPath $exe) { Start-Process -FilePath $exe }\n"
    )


def default_windows_exe() -> str:
    if getattr(sys, "frozen", False):
        return sys.executable
    prog = os.environ.get("ProgramFiles") or os.environ.get("ProgramFiles(x86)") or r"C:\Program Files"
    return os.path.join(prog, "Video2ArabicSubs", "Video2ArabicSubs.exe")


def _linux_relaunch_path(version: Optional[str] = None) -> Optional[str]:
    """Where to launch the updated app from on Linux."""
    if os.path.isdir("/opt/v2as"):
        cand = "/opt/v2as/v2as"
        if os.path.exists(cand):
            return cand
    home = os.path.expanduser("~")
    if version:
        ver = str(version).lstrip("v")
        # The portable .run extracts to ~/.local/share/v2as-<v>/v2as-<v>/v2as
        # (and links ~/.local/bin/v2as to it).
        for cand in (
            os.path.join(home, ".local", "share", f"v2as-{ver}", f"v2as-{ver}", "v2as"),
            os.path.join(home, ".local", "share", f"v2as-{ver}", "v2as"),
        ):
            if os.path.exists(cand):
                return cand
    cand = os.path.join(home, ".local", "bin", "v2as")
    if os.path.exists(cand):
        return cand
    return shutil.which("v2as")


def build_install_plan(
    downloaded: str,
    version: Optional[str] = None,
    system: Optional[str] = None,
    pid: Optional[int] = None,
    exe_path: Optional[str] = None,
) -> dict:
    """Pure helper: describe how ``downloaded`` will be installed.

    Returns a dict with ``kind`` (``windows`` | ``deb`` | ``run``),
    ``command`` (argv, for Linux), ``relaunch`` (command or exe) and the
    Windows helper ``script`` text when applicable.
    """
    system = system or sys.platform
    low = downloaded.lower()
    if _is_windows(system) or low.endswith(".exe"):
        relaunch = exe_path or default_windows_exe()
        return {
            "kind": "windows",
            "installer": downloaded,
            "script": windows_helper_script(pid or os.getpid(), downloaded, relaunch),
            "relaunch": relaunch,
            "action": "exit",
        }
    if low.endswith(".deb"):
        return {
            "kind": "deb",
            "command": ["pkexec", "apt-get", "install", "-y", downloaded],
            "relaunch": _linux_relaunch_path(version) or "/opt/v2as/v2as",
            "action": "relaunch",
        }
    if low.endswith(".run"):
        relaunch = _linux_relaunch_path(version) or os.path.join(
            os.path.expanduser("~"), ".local", "bin", "v2as")
        return {
            "kind": "run",
            "command": ["bash", downloaded, "--no-start"],
            "relaunch": relaunch,
            "action": "relaunch",
        }
    return {"kind": "unknown", "action": "error",
            "error": f"Unsupported update file: {os.path.basename(downloaded)}"}


def install_update(
    downloaded: str,
    version: Optional[str] = None,
    system: Optional[str] = None,
    pid: Optional[int] = None,
    exe_path: Optional[str] = None,
) -> dict:
    """Install a downloaded update. Blocking on Linux; detached on Windows."""
    plan = build_install_plan(downloaded, version=version, system=system,
                              pid=pid, exe_path=exe_path)
    kind = plan.get("kind")
    if kind == "windows":
        script_dir = os.path.join(tempfile.gettempdir(), "v2as-update")
        os.makedirs(script_dir, exist_ok=True)
        script_path = os.path.join(script_dir, "install-update.ps1")
        with open(script_path, "w", encoding="utf-8-sig") as fh:
            fh.write(plan["script"])
        flags = 0
        if hasattr(subprocess, "DETACHED_PROCESS"):
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-File", script_path],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True,
        )
        return plan

    if kind in ("deb", "run"):
        proc = subprocess.run(plan["command"], check=False)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Installer exited with code {proc.returncode}"
                + (" (permission denied?)" if kind == "deb" else ""))
        relaunch = plan.get("relaunch")
        if relaunch and os.path.exists(relaunch):
            try:
                subprocess.Popen([relaunch] if isinstance(relaunch, str) else relaunch,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            except Exception:  # noqa: BLE001
                pass
        return plan

    raise RuntimeError(plan.get("error") or "Unsupported update file")


# ── updater (background thread + event queue) ─────────────────────────────
class Updater:
    """Non-blocking update controller; drain :attr:`events` from the UI."""

    def __init__(self, current_version: Optional[str] = None,
                 system: Optional[str] = None):
        self.current_version = current_version or __version__
        self.system = system or sys.platform
        self.events: "queue.Queue[dict]" = queue.Queue()
        self.release: Optional[ReleaseInfo] = None
        self.asset: Optional[Asset] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def is_busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def emit(self, payload: dict) -> None:
        try:
            self.events.put_nowait(payload)
        except Exception:  # noqa: BLE001
            pass

    def drain(self, limit: int = 100) -> List[dict]:
        out: List[dict] = []
        for _ in range(limit):
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                break
        return out

    def _launch(self, target, *args) -> bool:
        if self.is_busy:
            return False
        self._thread = threading.Thread(target=target, args=args, daemon=True,
                                        name="v2a-updater")
        self._thread.start()
        return True

    # check ---------------------------------------------------------------
    def check(self, silent: bool = True, timeout: float = HTTP_TIMEOUT) -> bool:
        return self._launch(self._check_worker, silent, timeout)

    def _check_worker(self, silent: bool, timeout: float) -> None:
        try:
            release = fetch_latest_release(timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            self.emit({"type": "update_error", "error": str(exc), "silent": silent})
            return
        if release is None:
            self.emit({"type": "update_error",
                       "error": "Could not reach GitHub", "silent": silent})
            return
        self.release = release
        if not is_newer(release.version, self.current_version):
            self.emit({"type": "update_none", "version": self.current_version,
                       "silent": silent})
            return
        asset = select_asset(release.assets, system=self.system)
        if asset is None:
            self.emit({"type": "update_error",
                       "error": f"No installer asset for {self.system}",
                       "silent": silent, "version": release.version})
            return
        self.asset = asset
        self.emit({"type": "update_available", "version": release.version,
                   "tag": release.tag, "asset": asset, "notes": release.notes})

    # download + install -----------------------------------------------------
    def download_and_install(self, asset: Optional[Asset] = None,
                             version: Optional[str] = None) -> bool:
        asset = asset or self.asset
        version = version or (self.release.version if self.release else "")
        if asset is None:
            return False
        return self._launch(self._install_worker, asset, version)

    def _install_worker(self, asset: Asset, version: str) -> None:
        dest_dir = os.path.join(tempfile.gettempdir(), "v2as-update")
        dest = os.path.join(dest_dir, safe_filename(asset.name))

        def progress(done: int, total: int) -> None:
            pct = (100.0 * done / total) if total else 0.0
            self.emit({"type": "update_progress", "percent": pct,
                       "downloaded": done, "total": total})

        try:
            self.emit({"type": "update_progress", "percent": 0.0,
                       "downloaded": 0, "total": asset.size})
            download_file(asset.url, dest, progress=progress,
                          expected_sha256=asset.digest)
            self.emit({"type": "update_downloaded", "path": dest,
                       "version": version})
            self.emit({"type": "update_installing", "version": version})
            plan = install_update(dest, version=version, system=self.system)
            self.emit({"type": "update_installed", "version": version,
                       "action": plan.get("action", "exit"), "plan": plan})
        except Exception as exc:  # noqa: BLE001
            self.emit({"type": "update_error", "error": str(exc), "silent": False})
