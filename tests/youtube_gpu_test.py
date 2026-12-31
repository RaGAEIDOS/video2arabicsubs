"""Unit tests for the v0.4.5 features: YouTube captions, GPU selection, webview.

No network and no ML: every expensive/networked step is mocked.

Run:  python tests/youtube_gpu_test.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import pipeline as pipeline_mod                     # noqa: E402
from core import transcribe as tr_mod                         # noqa: E402
from core import youtube as yt_mod                            # noqa: E402
from core.models import JobOptions                            # noqa: E402

PASS = 0
FAIL = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ✔ {label}")
    else:
        FAIL += 1
        print(f"  ✘ {label}  {detail}")


# ── JobOptions ────────────────────────────────────────────────────────────
def test_options() -> None:
    print("\n[O1] JobOptions: device + prefer_youtube_subs")
    opts = JobOptions()
    check("device defaults to auto", opts.device == "auto")
    check("prefer YouTube captions defaults to True", opts.prefer_youtube_subs is True)
    check("gpu alias normalises to cuda", JobOptions(device="GPU").device == "cuda")
    check("invalid device rejected", _raises(lambda: JobOptions(device="tpu")))
    check("to_dict exposes new options",
          JobOptions(device="cpu").to_dict().get("device") == "cpu"
          and "prefer_youtube_subs" in JobOptions().to_dict())


def _raises(fn) -> bool:
    try:
        fn()
    except Exception:  # noqa: BLE001
        return True
    return False


# ── URL detection ─────────────────────────────────────────────────────────
def test_url_detection() -> None:
    print("\n[Y1] YouTube URL / video id detection")
    cases = {
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ?t=10": "dQw4w9WgXcQ",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/live/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://m.youtube.com/watch?feature=share&v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "comment: source https://www.youtube.com/watch?v=KnvbUiSxvbM thanks": "KnvbUiSxvbM",
    }
    for text, expected in cases.items():
        check(f"extracts id from {text[:48]}", yt_mod.find_youtube_video_id(text) == expected)
    check("non-YouTube URL returns None",
          yt_mod.find_youtube_video_id("https://example.com/watch?v=abc") is None)
    check("Arabic language codes recognised",
          yt_mod.is_arabic_language_code("ar")
          and yt_mod.is_arabic_language_code("ar-EG")
          and not yt_mod.is_arabic_language_code("en"))


def test_caption_parsers() -> None:
    print("\n[Y2] Caption parsers")
    json3 = (
        '{"events":[{"tStartMs":1000,"dDurationMs":2500,'
        '"segs":[{"utf8":"مرحبا "},{"utf8":"بالعالم"}]},'
        '{"tStartMs":4000,"dDurationMs":1000,"segs":[{"utf8":"سطر ثانٍ"}]}]}'
    )
    segs = yt_mod.parse_json3(json3)
    check("json3 parsed 2 segments", len(segs) == 2, str(segs))
    check("json3 text + timings",
          segs and segs[0]["text"] == "مرحبا بالعالم"
          and abs(segs[0]["start"] - 1.0) < 1e-6 and abs(segs[0]["end"] - 3.5) < 1e-6,
          str(segs[:1]))

    srv3 = (
        '<timedtext><body>'
        '<p t="500" d="1500"><s>أهلاً</s><s> بكم</s></p>'
        '<p t="3000" d="2000">في الفيديو</p>'
        '</body></timedtext>'
    )
    segs = yt_mod.parse_srv3(srv3)
    check("srv3 parsed 2 segments", len(segs) == 2, str(segs))
    check("srv3 text + timings",
          segs and segs[0]["text"] == "أهلاً بكم"
          and abs(segs[0]["start"] - 0.5) < 1e-6 and abs(segs[0]["end"] - 2.0) < 1e-6,
          str(segs[:1]))

    vtt = ("WEBVTT\n\n00:00:01.000 --> 00:00:02.500\nمرحبا\n\n"
           "00:00:03.000 --> 00:00:04.000\n<b>عالم</b>\n")
    segs = yt_mod.parse_vtt(vtt)
    check("vtt parsed 2 segments", len(segs) == 2, str(segs))
    check("vtt strips tags",
          segs and segs[1]["text"] == "عالم", str(segs))

    srt = ("1\n00:00:01,000 --> 00:00:02,000\nسطر أول\n\n"
           "2\n00:00:03,500 --> 00:00:04,250\nسطر ثانٍ\n")
    segs = yt_mod.parse_srt(srt)
    check("srt parsed 2 segments", len(segs) == 2, str(segs))
    check("srt timings", segs and abs(segs[1]["start"] - 3.5) < 1e-6, str(segs))

    check("clean_caption_text strips tags/entities/zero-width",
          yt_mod.clean_caption_text(" a &amp; <c>b</c>\u200b ") == "a & b")


def test_media_metadata_url() -> None:
    print("\n[Y3] YouTube URL from local media metadata")
    try:
        import imageio_ffmpeg
        import subprocess

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        with tempfile.TemporaryDirectory() as td:
            media = os.path.join(td, "clip.mp4")
            url = "https://www.youtube.com/watch?v=KnvbUiSxvbM"
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1",
                    "-metadata", f"comment={url}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", media,
                ],
                check=True,
                capture_output=True,
                timeout=60,
            )
            found = yt_mod.youtube_url_from_media(media)
            check("metadata comment URL detected", found == url, repr(found))
            plain = os.path.join(td, "plain.mp4")
            subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", plain,
                ],
                check=True,
                capture_output=True,
                timeout=60,
            )
            check("file without YouTube metadata returns None",
                  yt_mod.youtube_url_from_media(plain) is None)
    except Exception as exc:  # noqa: BLE001 — ffmpeg missing → skip gracefully
        print(f"  (skipped metadata test: {exc})")


# ── GPU / CPU device selection ────────────────────────────────────────────
class _FakeCuda:
    def __init__(self, available: bool):
        self._available = available
        self.emptied = False

    def is_available(self) -> bool:
        return self._available

    def get_device_name(self, _index: int = 0) -> str:
        return "NVIDIA Test GPU"

    def empty_cache(self) -> None:
        self.emptied = True


def _fake_torch(available: bool, cuda_version: str = "12.6"):
    mod = types.SimpleNamespace()
    mod.__version__ = "2.16.0+cu126" if cuda_version else "2.16.0+cpu"
    mod.version = types.SimpleNamespace(cuda=cuda_version or None)
    mod.cuda = _FakeCuda(available)
    mod.set_num_threads = lambda n: None
    return mod


def test_device_selection() -> None:
    print("\n[G1] GPU / CPU device selection")
    tr_mod._device_info_cache.clear()
    with mock.patch.object(tr_mod, "_torch", return_value=_fake_torch(True)):
        check("auto → cuda when GPU available", tr_mod.resolve_device("auto") == "cuda")
        check("cuda request → cuda", tr_mod.resolve_device("cuda") == "cuda")
        check("cpu request stays cpu", tr_mod.resolve_device("cpu") == "cpu")
        info = tr_mod.device_info("auto")
        check("device_info reports GPU name",
              info["device"] == "cuda" and info["cuda_available"] is True
              and info["gpu_name"] == "NVIDIA Test GPU", str(info))
    tr_mod._device_info_cache.clear()
    with mock.patch.object(tr_mod, "_torch", return_value=_fake_torch(False, "12.6")):
        check("auto → cpu when no GPU", tr_mod.resolve_device("auto") == "cpu")
        check("cuda request falls back to cpu", tr_mod.resolve_device("cuda") == "cpu")
        info = tr_mod.device_info("auto")
        check("device_info explains CPU fallback",
              info["device"] == "cpu" and info["cuda_available"] is False
              and "No CUDA GPU" in info["reason"], str(info))
    tr_mod._device_info_cache.clear()
    with mock.patch.object(tr_mod, "_torch", return_value=_fake_torch(False, "")):
        info = tr_mod.device_info("auto")
        check("CPU-only torch build explained",
              "CPU-only PyTorch" in info["reason"], str(info))
    tr_mod._device_info_cache.clear()


def test_transcribe_gpu_and_fallback() -> None:
    print("\n[G2] Whisper uses GPU then retries on CPU when GPU fails")
    calls = []
    loaded = []

    class _FakeWhisper:
        @staticmethod
        def load_model(size, device="cpu"):
            loaded.append((size, device))
            return types.SimpleNamespace(size=size, device=device)

        @staticmethod
        def transcribe(model, audio_path, language=None, verbose=False, fp16=False):
            calls.append((model.device, fp16))
            if model.device == "cuda":
                raise RuntimeError("CUDA out of memory")
            return {"segments": [{"start": 0.0, "end": 1.0, "text": "hello"}],
                    "language": "en"}

    fake_whisper = _FakeWhisper()
    notes = []
    with mock.patch.object(tr_mod, "_torch", return_value=_fake_torch(True)), \
         mock.patch.dict(sys.modules, {"whisper": fake_whisper}), \
         mock.patch.object(tr_mod, "_install_progress_hook", return_value=None):
        tr_mod.clear_model_cache()
        result = tr_mod.transcribe(
            "dummy.wav", model_size="tiny", language="en", device="auto",
            on_note=notes.append,
        )
    check("GPU attempted first with fp16", calls and calls[0] == ("cuda", True), str(calls))
    check("GPU failure retried on CPU without fp16",
          len(calls) == 2 and calls[1] == ("cpu", False), str(calls))
    check("result reports cpu device", result.get("device") == "cpu", str(result))
    check("note explains the fallback", notes and "retrying on CPU" in notes[0], str(notes))
    check("segments preserved after fallback",
          result["segments"][0]["text"] == "hello", str(result))

    # Explicit CPU preference never touches CUDA.
    calls.clear()
    loaded.clear()
    with mock.patch.object(tr_mod, "_torch", return_value=_fake_torch(True)), \
         mock.patch.dict(sys.modules, {"whisper": fake_whisper}), \
         mock.patch.object(tr_mod, "_install_progress_hook", return_value=None):
        tr_mod.clear_model_cache()
        result = tr_mod.transcribe("dummy.wav", model_size="tiny", language="en", device="cpu")
    check("device=cpu forces CPU", result.get("device") == "cpu"
          and calls == [("cpu", False)], str(calls))

    # Model cache is keyed by (model_size, device).
    cache_check = []
    loaded.clear()
    with mock.patch.object(tr_mod, "_torch", return_value=_fake_torch(True)), \
         mock.patch.dict(sys.modules, {"whisper": fake_whisper}):
        tr_mod.clear_model_cache()
        m1 = tr_mod.load_model("tiny", "cuda")
        m2 = tr_mod.load_model("tiny", "cuda")
        m3 = tr_mod.load_model("tiny", "cpu")
        cache_check = [m1 is m2, m1 is not m3, len(loaded)]
    check("model cache reuses per (size, device)",
          cache_check == [True, True, 2], str(cache_check))


# ── Pipeline: YouTube captions short-circuit & fallback ───────────────────
def test_pipeline_youtube_shortcut() -> None:
    print("\n[P1] Pipeline reuses existing Arabic YouTube captions")
    yt_result = {
        "video_id": "KnvbUiSxvbM",
        "language": "ar",
        "kind": "auto",
        "source": "test",
        "title": "",
        "segments": [
            {"start": 0.0, "end": 2.0, "text": "مرحباً بكم"},
            {"start": 2.5, "end": 4.0, "text": "في هذا الفيديو"},
        ],
    }
    with tempfile.TemporaryDirectory() as td:
        media = os.path.join(td, "video.mp4")
        Path(media).write_bytes(b"not-a-real-video")
        out = os.path.join(td, "out")
        opts = JobOptions(
            output_format="srt", add_credit=False, prefer_youtube_subs=True,
        )
        with mock.patch.object(yt_mod, "youtube_url_from_media",
                               return_value="https://www.youtube.com/watch?v=KnvbUiSxvbM"), \
             mock.patch.object(yt_mod, "fetch_arabic_subtitles", return_value=yt_result) as fetch, \
             mock.patch.object(pipeline_mod.audio_mod, "probe_duration", return_value=4.0), \
             mock.patch.object(pipeline_mod.audio_mod, "extract_audio",
                               side_effect=AssertionError("audio must not be extracted")), \
             mock.patch.object(pipeline_mod.transcribe_mod, "transcribe",
                               side_effect=AssertionError("whisper must not run")), \
             mock.patch.object(pipeline_mod.translate_mod, "translate_batch",
                               side_effect=AssertionError("translation must not run")):
            result = pipeline_mod.run_pipeline(
                media, out, opts, base_name="video", cache_dir=td,
            )
        srt_path = Path(out) / "video.srt"
        srt_text = srt_path.read_text(encoding="utf-8") if srt_path.exists() else ""
        check("captions_source is youtube", result.captions_source == "youtube",
              result.captions_source)
        check("fetch called with the detected URL",
              fetch.call_args and fetch.call_args.args[0].endswith("KnvbUiSxvbM"),
              str(fetch.call_args))
        check("Arabic cues taken verbatim",
              [c.text for c in result.cues] == ["مرحباً بكم", "في هذا الفيديو"],
              str([c.text for c in result.cues]))
        check("SRT written with Arabic text",
              srt_path.exists() and "مرحباً بكم" in srt_text, srt_text[:120])
        check("language reported as ar", result.language == "ar")
        check("no warnings", result.warnings == [], str(result.warnings))


def test_pipeline_falls_back_to_whisper() -> None:
    print("\n[P2] Pipeline falls back to Whisper when no Arabic captions exist")
    seen = {}

    def fake_transcribe(audio_path, **kwargs):
        seen.update(kwargs)
        return {
            "segments": [{"start": 0.0, "end": 2.0, "text": "Hello world"}],
            "language": "en",
            "device": "cuda",
        }

    with tempfile.TemporaryDirectory() as td:
        media = os.path.join(td, "video.mp4")
        Path(media).write_bytes(b"not-a-real-video")
        wav = os.path.join(td, "video.wav")
        Path(wav).write_bytes(b"RIFF")
        out = os.path.join(td, "out")
        opts = JobOptions(
            output_format="srt", add_credit=False, prefer_youtube_subs=True,
            device="auto",
        )
        with mock.patch.object(yt_mod, "youtube_url_from_media",
                               return_value="https://www.youtube.com/watch?v=KnvbUiSxvbM"), \
             mock.patch.object(yt_mod, "fetch_arabic_subtitles", return_value=None), \
             mock.patch.object(pipeline_mod.audio_mod, "extract_audio", return_value=wav), \
             mock.patch.object(pipeline_mod.audio_mod, "probe_duration", return_value=2.0), \
             mock.patch.object(pipeline_mod.transcribe_mod, "transcribe",
                               side_effect=fake_transcribe), \
             mock.patch.object(pipeline_mod.translate_mod, "translate_batch",
                               return_value=["مرحباً بالعالم"]):
            result = pipeline_mod.run_pipeline(
                media, out, opts, base_name="video", cache_dir=td,
            )
        check("captions_source is whisper", result.captions_source == "whisper",
              result.captions_source)
        check("device preference forwarded to Whisper", seen.get("device") == "auto",
              str(seen))
        check("translated cue written",
              [c.text for c in result.cues] == ["مرحباً بالعالم"],
              str([c.text for c in result.cues]))
        check("SRT file exists", (Path(out) / "video.srt").exists())


def test_pipeline_can_disable_youtube() -> None:
    print("\n[P3] prefer_youtube_subs=False skips the YouTube lookup")
    with tempfile.TemporaryDirectory() as td:
        media = os.path.join(td, "video.mp4")
        Path(media).write_bytes(b"x")
        wav = os.path.join(td, "video.wav")
        Path(wav).write_bytes(b"RIFF")
        with mock.patch.object(yt_mod, "youtube_url_from_media",
                               side_effect=AssertionError("must not inspect")), \
             mock.patch.object(pipeline_mod.audio_mod, "extract_audio", return_value=wav), \
             mock.patch.object(pipeline_mod.audio_mod, "probe_duration", return_value=1.0), \
             mock.patch.object(pipeline_mod.transcribe_mod, "transcribe",
                               return_value={"segments": [], "language": "en", "device": "cpu"}), \
             mock.patch.object(pipeline_mod.translate_mod, "translate_batch", return_value=[]):
            result = pipeline_mod.run_pipeline(
                media, os.path.join(td, "out"),
                JobOptions(output_format="srt", add_credit=False,
                           prefer_youtube_subs=False),
                base_name="video", cache_dir=td,
            )
        check("no YouTube lookup performed", result.captions_source == "whisper",
              result.captions_source)


# ── Web integration (no network) ──────────────────────────────────────────
def test_web_health_shape() -> None:
    print("\n[W1] /api/health exposes device + YouTube capabilities")
    try:
        from web import main as web_main
    except Exception as exc:  # noqa: BLE001 — web deps optional
        print(f"  (skipped: {exc})")
        return
    health = web_main.health()
    check("health includes device info",
          isinstance(health.get("device"), dict)
          and health["device"].get("device") in ("cuda", "cpu"), str(health.get("device")))
    check("health includes youtube info",
          isinstance(health.get("youtube"), dict)
          and "arabic_subtitles" in health["youtube"], str(health.get("youtube")))
    check("defaults include device + prefer_youtube_subs",
          health["defaults"].get("device") == "auto"
          and health["defaults"].get("prefer_youtube_subs") is True)

    opts = web_main._build_options(
        "small", "auto", "argos", "both", False, False,
        add_credit="false", device="cpu", prefer_youtube_subs="false",
    )
    check("_build_options forwards device", opts.device == "cpu")
    check("_build_options forwards prefer_youtube_subs",
          opts.prefer_youtube_subs is False)
    default_yt = web_main._build_options(
        "small", "auto", "argos", "both", False, False,
    )
    check("prefer_youtube_subs defaults ON when form field omitted",
          default_yt.prefer_youtube_subs is True)


def main() -> int:
    test_options()
    test_url_detection()
    test_caption_parsers()
    test_media_metadata_url()
    test_device_selection()
    test_transcribe_gpu_and_fallback()
    test_pipeline_youtube_shortcut()
    test_pipeline_falls_back_to_whisper()
    test_pipeline_can_disable_youtube()
    test_web_health_shape()
    print(f"\n{'=' * 50}\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
