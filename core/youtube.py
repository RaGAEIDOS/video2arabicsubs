"""YouTube helpers: find a video's origin and reuse its Arabic subtitles.

Two use-cases are covered:

* **Local file that came from YouTube** — the file's metadata (title/comment/
  description tags written by ``yt-dlp`` or similar tools) often contains a
  ``youtube.com/watch?v=…`` URL. :func:`youtube_url_from_media` reads it with
  FFmpeg (no extra dependency).
* **Video with existing Arabic captions** — :func:`fetch_arabic_subtitles`
  asks YouTube for manually uploaded **or** auto-generated Arabic captions
  (via ``youtube-transcript-api``, with a ``yt-dlp`` fallback). When found,
  the pipeline skips Whisper + translation and writes those subtitles
  directly. When not found, the caller simply falls back to the normal
  Whisper + Argos/Google pipeline.

Everything here is best-effort: network/parse errors return ``None`` and
never break the pipeline.
"""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
import threading
import urllib.request
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple

#: Matches every common YouTube URL form (watch, youtu.be, shorts, live, embed).
_YT_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?"
    r"(?:youtube\.com/(?:watch\?(?:[^\s\"'<>]*?&)?v=|shorts/|live/|embed/|v/)"
    r"|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})",
    re.IGNORECASE,
)
#: yt-dlp-style ``[dQw4w9WgXcQ]`` suffix in a filename.
_YT_BRACKET_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")

_url_cache: Dict[Tuple[str, float, int], Optional[str]] = {}
_url_cache_lock = threading.Lock()

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# ── video-id / URL discovery ──────────────────────────────────────────────
def find_youtube_video_id(text: str) -> Optional[str]:
    """Extract an 11-char YouTube video id from a URL or arbitrary text."""
    if not text:
        return None
    match = _YT_URL_RE.search(str(text))
    if match:
        return match.group(1)
    return None


def is_arabic_language_code(code: str) -> bool:
    c = (code or "").strip().lower()
    return c == "ar" or c.startswith("ar-") or c.startswith("ar_")


def _no_window_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _ffmpeg_exe() -> Optional[str]:
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            return exe
    except Exception:  # noqa: BLE001
        pass
    import shutil

    return shutil.which("ffmpeg")


def _metadata_text(path: str) -> str:
    """Return FFmpeg's metadata dump for ``path`` (empty string on failure)."""
    ffmpeg = _ffmpeg_exe()
    if not ffmpeg:
        return ""
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", path],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            creationflags=_no_window_flags(),
        )
        return (proc.stderr or "") + "\n" + (proc.stdout or "")
    except Exception:  # noqa: BLE001
        return ""


def youtube_url_from_media(path: str) -> Optional[str]:
    """Best-effort YouTube URL for a local media file (metadata or filename).

    Checks the file's metadata tags first (``comment``/``description`` often
    contain the original YouTube link), then the filename itself. Results are
    cached per ``(path, mtime, size)``.
    """
    if not path:
        return None
    try:
        stat = os.stat(path)
        key = (os.path.abspath(path), float(stat.st_mtime), int(stat.st_size))
    except OSError:
        return None
    with _url_cache_lock:
        if key in _url_cache:
            return _url_cache[key]

    found: Optional[str] = None
    base = os.path.basename(path)
    vid = find_youtube_video_id(base)
    if vid:
        found = f"https://www.youtube.com/watch?v={vid}"
    else:
        meta = _metadata_text(path)
        vid = find_youtube_video_id(meta)
        if vid:
            found = f"https://www.youtube.com/watch?v={vid}"
        else:
            m = _YT_BRACKET_RE.search(os.path.splitext(base)[0])
            if m:
                found = f"https://www.youtube.com/watch?v={m.group(1)}"

    with _url_cache_lock:
        _url_cache[key] = found
    return found


# ── caption parsing ───────────────────────────────────────────────────────
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def clean_caption_text(text: str) -> str:
    value = html.unescape(str(text or ""))
    value = _TAG_RE.sub("", value)
    value = value.replace("\u200b", "").replace("\ufeff", "")
    value = _WS_RE.sub(" ", value)
    return value.strip()


def _normalize_segments(segments: List[dict]) -> List[dict]:
    out: List[dict] = []
    for seg in segments:
        text = clean_caption_text(seg.get("text", ""))
        if not text:
            continue
        try:
            start = max(0.0, float(seg.get("start", 0.0)))
            end = float(seg.get("end", start + 1.0))
        except (TypeError, ValueError):
            continue
        if end <= start:
            end = start + 1.0
        out.append({"start": round(start, 3), "end": round(end, 3), "text": text})
    out.sort(key=lambda s: (s["start"], s["end"]))
    return out


def _ts_to_seconds(hours: str, minutes: str, seconds: str, frac: str) -> float:
    ms = float("0." + frac) if frac else 0.0
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + ms


_SRT_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


def parse_srt(text: str) -> List[dict]:
    """Parse SubRip text into ``[{start, end, text}]`` (tolerant)."""
    segments: List[dict] = []
    for block in re.split(r"\r?\n\r?\n+", str(text or "").strip()):
        lines = [line.strip("\ufeff") for line in block.splitlines()]
        time_idx = None
        match = None
        for i, line in enumerate(lines):
            m = _SRT_TIME_RE.search(line)
            if m:
                time_idx = i
                match = m
                break
        if match is None or time_idx is None:
            continue
        start = _ts_to_seconds(*match.groups()[:4])
        end = _ts_to_seconds(*match.groups()[4:8])
        body = " ".join(lines[time_idx + 1:])
        segments.append({"start": start, "end": end, "text": body})
    return _normalize_segments(segments)


def parse_vtt(text: str) -> List[dict]:
    """Parse WebVTT text into ``[{start, end, text}]``."""
    segments: List[dict] = []
    raw = str(text or "").replace("\ufeff", "")
    blocks = re.split(r"\r?\n\r?\n+", raw)
    time_re = re.compile(
        r"(\d{1,2}):(\d{2}):(\d{2})[.,](\d{1,3})\s*-->\s*"
        r"(\d{1,2}):(\d{2}):(\d{2})[.,](\d{1,3})"
    )
    for block in blocks:
        lines = block.splitlines()
        for i, line in enumerate(lines):
            m = time_re.search(line)
            if not m:
                continue
            start = _ts_to_seconds(*m.groups()[:4])
            end = _ts_to_seconds(*m.groups()[4:8])
            body = " ".join(
                ln for ln in lines[i + 1:]
                if ln.strip() and not ln.strip().startswith(("NOTE", "STYLE", "REGION"))
            )
            segments.append({"start": start, "end": end, "text": body})
            break
    return _normalize_segments(segments)


def parse_json3(text: str) -> List[dict]:
    """Parse YouTube ``json3`` caption JSON into ``[{start, end, text}]``."""
    try:
        data = json.loads(str(text or ""))
    except Exception:  # noqa: BLE001
        return []
    segments: List[dict] = []
    for event in data.get("events") or []:
        segs = event.get("segs") or []
        if not segs:
            continue
        body = "".join(str(s.get("utf8", "")) for s in segs)
        start_ms = event.get("tStartMs")
        dur_ms = event.get("dDurationMs")
        if start_ms is None:
            continue
        start = float(start_ms) / 1000.0
        end = start + (float(dur_ms) / 1000.0 if dur_ms else 1.5)
        segments.append({"start": start, "end": end, "text": body})
    return _normalize_segments(segments)


def parse_srv3(text: str) -> List[dict]:
    """Parse YouTube ``srv3`` timedtext XML into ``[{start, end, text}]``."""
    segments: List[dict] = []
    try:
        root = ET.fromstring(str(text or ""))
    except Exception:  # noqa: BLE001
        return []
    for p in root.iter():
        if not p.tag.endswith("p"):
            continue
        t = p.attrib.get("t")
        d = p.attrib.get("d")
        if t is None:
            continue
        start = float(t) / 1000.0
        end = start + (float(d) / 1000.0 if d else 1.5)
        body = "".join(p.itertext())
        segments.append({"start": start, "end": end, "text": body})
    return _normalize_segments(segments)


def _parse_caption(fmt: str, raw: bytes) -> List[dict]:
    text = raw.decode("utf-8", "replace")
    fmt = (fmt or "").lower()
    if fmt in ("json3", "json"):
        return parse_json3(text)
    if fmt in ("srv3", "srv2", "srv1", "xml"):
        return parse_srv3(text)
    if fmt == "vtt":
        return parse_vtt(text)
    if fmt == "srt":
        return parse_srt(text)
    # Unknown format: try each parser in turn.
    for parser in (parse_json3, parse_srv3, parse_vtt, parse_srt):
        out = parser(text)
        if out:
            return out
    return []


# ── fetching ──────────────────────────────────────────────────────────────
def _segments_from_snippets(snippets) -> List[dict]:
    segments: List[dict] = []
    for snip in snippets or []:
        if isinstance(snip, dict):
            text = snip.get("text", "")
            start = snip.get("start", 0.0)
            duration = snip.get("duration", 1.0)
        else:
            text = getattr(snip, "text", "")
            start = getattr(snip, "start", 0.0)
            duration = getattr(snip, "duration", 1.0)
        try:
            start_f = float(start)
            dur_f = float(duration or 0.0)
        except (TypeError, ValueError):
            continue
        segments.append({
            "start": start_f,
            "end": start_f + (dur_f if dur_f > 0 else 1.5),
            "text": text,
        })
    return _normalize_segments(segments)


def _fetch_via_transcript_api(video_id: str) -> Optional[dict]:
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except Exception:  # noqa: BLE001
        return None
    try:
        try:
            api = YouTubeTranscriptApi()
            listing = api.list(video_id)
        except AttributeError:  # older youtube-transcript-api (<1.0)
            listing = YouTubeTranscriptApi.list_transcripts(video_id)
        candidates = []
        for tr in listing:
            code = str(getattr(tr, "language_code", "") or "")
            if is_arabic_language_code(code):
                candidates.append(tr)
        if not candidates:
            return None
        candidates.sort(key=lambda tr: (
            bool(getattr(tr, "is_generated", False)),
            str(getattr(tr, "language_code", "") or "").lower() != "ar",
        ))
        chosen = candidates[0]
        fetched = chosen.fetch()
        raw = getattr(fetched, "snippets", fetched)
        segments = _segments_from_snippets(raw)
        if not segments:
            return None
        generated = bool(getattr(chosen, "is_generated", False))
        return {
            "video_id": video_id,
            "segments": segments,
            "language": "ar",
            "kind": "auto" if generated else "manual",
            "source": "youtube-transcript-api",
            "title": "",
        }
    except Exception:  # noqa: BLE001 — IP block / no transcript / network
        return None


def _download_caption_url(url: str, fmt: str, timeout: float) -> List[dict]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _UA,
            "Accept": "*/*",
            "Referer": "https://www.youtube.com/",
            "Origin": "https://www.youtube.com",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return _parse_caption(fmt, raw)


def _fetch_via_ytdlp(video_id: str, timeout: float = 25.0) -> Optional[dict]:
    try:
        import yt_dlp
    except Exception:  # noqa: BLE001
        return None
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": timeout,
            "noplaylist": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(info, dict):
        return None

    candidates: List[Tuple[str, str, List[dict]]] = []
    for lang, formats in (info.get("subtitles") or {}).items():
        if is_arabic_language_code(lang) and formats:
            candidates.append(("manual", lang, formats))
    original_lang = str(info.get("language") or "").lower()
    if original_lang.startswith("ar"):
        for lang, formats in (info.get("automatic_captions") or {}).items():
            if is_arabic_language_code(lang) and formats:
                candidates.append(("auto", lang, formats))
    if not candidates:
        return None

    fmt_order = ("json3", "srv3", "srt", "vtt")
    for kind, lang, formats in candidates:
        for want in fmt_order:
            for fmt in formats:
                ext = str(fmt.get("ext") or "").lower()
                if ext != want or not fmt.get("url"):
                    continue
                try:
                    segments = _download_caption_url(fmt["url"], ext, timeout)
                except Exception:  # noqa: BLE001 — try next format
                    continue
                if segments:
                    return {
                        "video_id": video_id,
                        "segments": segments,
                        "language": "ar",
                        "kind": kind,
                        "source": "yt-dlp",
                        "title": str(info.get("title") or ""),
                    }
    return None


def fetch_arabic_subtitles(url_or_id: str, timeout: float = 25.0) -> Optional[dict]:
    """Fetch existing Arabic subtitles for a YouTube video.

    Returns ``{"video_id", "segments", "language": "ar", "kind", "source",
    "title"}`` or ``None`` when the video has no Arabic captions / YouTube is
    unreachable. Manual captions are preferred over auto-generated ones.
    """
    if not url_or_id:
        return None
    video_id = find_youtube_video_id(str(url_or_id))
    if not video_id:
        raw = str(url_or_id).strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", raw):
            video_id = raw
    if not video_id:
        return None

    result = _fetch_via_transcript_api(video_id)
    if result is not None:
        return result
    result = _fetch_via_ytdlp(video_id, timeout=timeout)
    return result


def youtube_support() -> dict:
    """Capability report for the health endpoint."""
    transcript_api = False
    ytdlp = False
    try:
        import youtube_transcript_api  # noqa: F401
        transcript_api = True
    except Exception:  # noqa: BLE001
        pass
    try:
        import yt_dlp  # noqa: F401
        ytdlp = True
    except Exception:  # noqa: BLE001
        pass
    return {
        "arabic_subtitles": transcript_api or ytdlp,
        "transcript_api": transcript_api,
        "yt_dlp": ytdlp,
    }
