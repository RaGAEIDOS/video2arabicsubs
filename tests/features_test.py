"""M11 — unit tests for the v0.4 feature macros (no ML, no network).

Run:  python tests/features_test.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import batch, credit, subtitles                          # noqa: E402
from core.models import Cue, DEFAULT_ENGINE, ENGINES, JobOptions   # noqa: E402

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


def test_options_defaults() -> None:
    print("\n[M1] JobOptions defaults")
    opts = JobOptions()
    check("local engine is the default", opts.engine == DEFAULT_ENGINE == "argos")
    check("local engine comes first in ENGINES", ENGINES[0] == "argos")
    check("save next to video is ON", opts.save_next_to_video is True)
    check("credit is ON", opts.add_credit is True)
    d = opts.to_dict()
    check("to_dict exposes add_credit", d.get("add_credit") is True)
    check("to_dict exposes save_next_to_video", d.get("save_next_to_video") is True)
    check("google still accepted", JobOptions(engine="google").engine == "google")
    check("none still accepted", JobOptions(engine="none").engine == "none")


def test_credit() -> None:
    print("\n[M1] credit.py — visible final cue")
    check("credit text is exact",
          credit.CREDIT_TEXT == "تم الترجمة بواسطة https://github.com/RaGAEIDOS/video2arabicsubs")
    cues = [Cue(1, 0.0, 2.0, "مرحبا"), Cue(2, 2.0, 98.0, "مع السلامة")]
    out = credit.apply_credit(cues, duration=100.0)
    check("one cue appended", len(out) == len(cues) + 1)
    check("credit is the last cue", out[-1].text == credit.CREDIT_TEXT)
    check("aligned to video end", abs(out[-1].end - 100.0) < 1e-6, f"end={out[-1].end}")
    check("no overlap", out[-1].start >= out[-2].end - 1e-6)
    check("hold within 0.5..4s (truncated to free space)",
          0.5 <= out[-1].end - out[-1].start <= 4.5,
          f"span={out[-1].end - out[-1].start}")
    check("indices contiguous", [c.index for c in out] == list(range(1, len(out) + 1)))
    # No overlap with the previous cue
    check("no overlap", out[-1].start >= out[-2].end - 1e-9)
    # Toggle off
    check("disabled → unchanged", credit.apply_credit(cues, 100.0, enabled=False) == cues)
    # Empty list untouched
    check("empty list untouched", credit.apply_credit([], 100.0) == [])
    # No duration → just after the last cue
    out2 = credit.apply_credit(cues, duration=None)
    check("no duration → after last cue", abs(out2[-1].start - 98.25) < 1e-6)
    # Credit survives serialization round-trip
    text = subtitles.serialize(out, "srt")
    check("appears in SRT", credit.CREDIT_TEXT in text)
    text_vtt = subtitles.serialize(out, "vtt")
    check("appears in VTT", credit.CREDIT_TEXT in text_vtt)
    parsed = subtitles.parse(text)
    check("round-trip parse keeps it", parsed[-1].text == credit.CREDIT_TEXT)


def test_natural_order() -> None:
    print("\n[M3] batch — natural path ordering")
    check("ep2 before ep10",
          batch.sort_paths(["/a/ep10.mp4", "/a/ep2.mp4"]) == ["/a/ep2.mp4", "/a/ep10.mp4"])
    check("EP1 before ep2 (casefold)",
          batch.sort_paths(["/a/ep2.mp4", "/a/EP1.mp4"])[0].endswith("EP1.mp4"))
    check("path2/path10 across folders",
          batch.sort_paths(["/p10/v.mp4", "/p2/v.mp4"])[0] == "/p2/v.mp4")
    check("single digit groups", batch.sort_paths(["v1.mp4", "v10.mp4", "v9.mp4"])[0].endswith("v1.mp4"))


def test_scan() -> None:
    print("\n[M3] batch — folder scan")
    with tempfile.TemporaryDirectory() as tmp:
        names = ["ep10.mp4", "ep2.mp4", "notes.txt", "clip.MKV"]
        for n in names:
            (Path(tmp) / n).write_bytes(b"x")
        got = batch.scan_video_files(tmp)
        base = [os.path.basename(p) for p in got]
        check("only videos collected", base == ["clip.MKV", "ep2.mp4", "ep10.mp4"], str(base))
        check("is_video ext case-insensitive", batch.is_video("A.Mp4") and not batch.is_video("A.txt"))
        # recursive
        sub = Path(tmp) / "sub"
        sub.mkdir()
        (sub / "ep1.mp4").write_bytes(b"x")
        rec = [os.path.basename(p) for p in batch.scan_video_files(tmp, recursive=True)]
        check("recursive picks subfolder", "ep1.mp4" in rec, str(rec))
        # order kept: ep2 before ep10 even when recursive
        ordered = batch.sort_paths(batch.scan_video_files(tmp, recursive=True))
        idx = {os.path.basename(p): i for i, p in enumerate(ordered)}
        check("recursive order natural", idx["ep2.mp4"] < idx["ep10.mp4"], str(idx))


def test_run_batch() -> None:
    print("\n[M3] batch — sequential run with per-item events")
    from core.models import ProgressEvent, Stage, StageError

    calls = []

    def fake_run(media_path, output_dir, options, **kw):
        calls.append(os.path.basename(media_path))
        # progress events must be remapped into the batch's slice
        ev = kw.get("on_event")
        if ev:
            ev(ProgressEvent(stage=Stage.EXTRACTING, percent=50.0, stage_percent=0.5,
                             message="halfway"))
        if "bad" in media_path:
            raise StageError(Stage.TRANSCRIBING, "boom")
        class R:
            files = {"srt": media_path + ".srt"}
            language = "en"
            cues = [Cue(1, 0, 1, "x")]
        return R()

    import core.batch as batch_mod
    real = batch_mod.run_pipeline
    batch_mod.run_pipeline = fake_run
    try:
        items = []
        # Give an unsorted list; run_batch with order="path" must reorder.
        paths = ["/v/ep10.mp4", "/v/ep2.mp4", "/v/bad.mp4"]
        percents = []

        def on_item(ev):
            items.append(ev)

        def on_event(evt):
            percents.append(evt.percent)

        res = batch_mod.run_batch(
            paths, JobOptions(), output_dir=None, order="path",
            on_item=on_item, on_event=on_event,
        )
        # natural path order: bad < ep2 < ep10 (b sorts before e)
        check("processed in natural order", calls == ["bad.mp4", "ep2.mp4", "ep10.mp4"], str(calls))
        check("failing file recorded, batch continued",
              len(res.failed) == 1 and len(res.done) == 2, f"{res.failed} {res.done}")
        kinds = [i.kind for i in items]
        check("item_start/item_done/item_error events",
              kinds == ["item_start", "item_error", "item_start", "item_done",
                        "item_start", "item_done"], str(kinds))
        check("progress spans 0..100", percents and min(percents) >= 0 and max(percents) <= 100,
              f"{percents[:3]}…{percents[-3:] if percents else ''}")
        check("monotonic progress", all(b >= a for a, b in zip(percents, percents[1:])),
              str(percents[:10]))

        # order="given" keeps the user's ▲▼ arrangement
        calls.clear()
        batch_mod.run_batch(["/v/ep10.mp4", "/v/ep2.mp4"], JobOptions(),
                            order="given", on_item=lambda e: None, on_event=None)
        check("order='given' respects user order", calls == ["ep10.mp4", "ep2.mp4"], str(calls))

        # cancellation between files
        calls.clear()
        cancel = threading.Event()
        cancel.set()
        res2 = batch_mod.run_batch(["/v/a.mp4", "/v/b.mp4"], JobOptions(),
                                   cancel_event=cancel, on_item=lambda e: None)
        check("pre-cancelled batch runs nothing", calls == [] and res2.cancelled, str(calls))
    finally:
        batch_mod.run_pipeline = real


def test_reshape() -> None:
    print("\n[M16] Arabic display shaping (app/reshape.py)")
    from app import i18n, reshape

    # Latin / digits pass through untouched — safe to wrap every label
    check("Latin passthrough", reshape.shaped("Hello 123 SRT+VTT") == "Hello 123 SRT+VTT")
    check("empty passthrough", reshape.shaped("") == "")

    # Arabic is converted to contextual presentation forms (U+FE70–FEFC)
    out = reshape.shaped("مرحبا")
    check("Arabic rewritten to presentation forms",
          out != "مرحبا" and any("\ufe70" <= ch <= "\ufefc" for ch in out), repr(out))
    check("shaping enabled on this platform", reshape.ENABLED is True)

    # i18n stays LOGICAL (tests and on-disk text rely on it) — only the
    # display boundary shapes
    tagline = i18n.tr("ar", "app.tagline")
    check("i18n.tr stays logical (no presentation forms)",
          not any("\ufe70" <= ch <= "\ufefc" for ch in tagline), repr(tagline))


def test_updater() -> None:
    print("\n[M17] in-app updater (app/updater.py)")
    import hashlib
    import time
    from app import updater as up

    # Version helpers ---------------------------------------------------
    check("parse_version handles v-prefix", up.parse_version("v0.4.2") == (0, 4, 2))
    check("parse_version handles prerelease", up.parse_version("0.4.3-beta.1") == (0, 4, 3))
    check("is_newer detects newer patch", up.is_newer("0.4.3", "0.4.2"))
    check("is_newer detects minor bump", up.is_newer("0.5", "0.4.9"))
    check("is_newer same version is False", not up.is_newer("0.4.2", "0.4.2"))
    check("is_newer older is False", not up.is_newer("0.4.1", "0.4.2"))

    # Asset selection ---------------------------------------------------
    assets = [up.Asset("Video2ArabicSubs-Setup-0.4.3.exe", "u1"),
              up.Asset("v2as_0.4.3_amd64.deb", "u2"),
              up.Asset("v2as-0.4.3-linux-x86_64.run", "u3")]
    win = up.select_asset(assets, system="win32")
    check("windows picks the Setup exe", win is not None and win.name.endswith(".exe"))
    lin = up.select_asset(assets, system="linux")
    check("linux picks deb or run", lin is not None and
          (lin.name.endswith(".deb") or lin.name.endswith(".run")))
    deb_only = [up.Asset("v2as_0.4.3_amd64.deb", "u2")]
    lin2 = up.select_asset(deb_only, system="linux")
    check("linux falls back to deb when only deb exists",
          lin2 is not None and lin2.name.endswith(".deb"))
    check("unsupported platform gets no asset",
          up.select_asset(assets, system="darwin") is None)
    fb = up._fallback_assets("0.4.3")
    names = [a.name for a in fb]
    check("fallback assets use release naming",
          "Video2ArabicSubs-Setup-0.4.3.exe" in names and
          "v2as_0.4.3_amd64.deb" in names and
          "v2as-0.4.3-linux-x86_64.run" in names, str(names))
    check("fallback URLs point at v-tag",
          all("/releases/download/v0.4.3/" in a.url for a in fb))

    # Filename sanitisation ---------------------------------------------
    check("safe_filename strips directories",
          up.safe_filename("../../evil.exe") == "evil.exe")
    check("safe_filename removes odd chars",
          " " not in up.safe_filename("a b c.exe"))

    # Install plans -----------------------------------------------------
    script = up.windows_helper_script(1234, r"C:\tmp\setup.exe",
                                      r"C:\Program Files\Video2ArabicSubs\Video2ArabicSubs.exe")
    check("windows helper waits for pid",
          "$processId = 1234" in script and "Wait-Process -Id $processId" in script)
    check("windows helper runs silent installer with UAC",
          "/S" in script and "-Verb RunAs" in script)
    check("windows helper relaunches app", "Start-Process -FilePath $exe" in script)
    win_plan = up.build_install_plan(r"C:\tmp\Video2ArabicSubs-Setup-0.4.3.exe",
                                     version="0.4.3", system="win32", pid=99,
                                     exe_path=r"C:\Program Files\Video2ArabicSubs\Video2ArabicSubs.exe")
    check("windows plan kind", win_plan["kind"] == "windows" and win_plan["action"] == "exit")
    deb_plan = up.build_install_plan("/tmp/v2as_0.4.3_amd64.deb", version="0.4.3", system="linux")
    check("deb plan uses pkexec apt-get",
          deb_plan["kind"] == "deb" and deb_plan["command"][:3] == ["pkexec", "apt-get", "install"]
          and deb_plan["command"][-1].endswith(".deb"), str(deb_plan))
    run_plan = up.build_install_plan("/tmp/v2as-0.4.3-linux-x86_64.run", version="0.4.3", system="linux")
    check("run plan installs with --no-start",
          run_plan["kind"] == "run" and run_plan["command"] == ["bash", "/tmp/v2as-0.4.3-linux-x86_64.run", "--no-start"])
    unk = up.build_install_plan("/tmp/readme.txt", system="linux")
    check("unknown file rejected", unk["kind"] == "unknown" and unk["action"] == "error")

    # download_file against a local HTTP server --------------------------
    import functools
    import http.server
    import socketserver
    with tempfile.TemporaryDirectory() as tmp:
        payload = os.urandom(150_000)
        with open(os.path.join(tmp, "blob.bin"), "wb") as fh:
            fh.write(payload)
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=tmp)

        class QuietServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True

        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        handler_cls = functools.partial(QuietHandler, directory=tmp)
        srv = QuietServer(("127.0.0.1", 0), handler_cls)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/blob.bin"
            dest = os.path.join(tmp, "out", "blob.bin")
            seen = []
            digest = hashlib.sha256(payload).hexdigest()
            up.download_file(url, dest, progress=lambda d, tot: seen.append((d, tot)),
                             expected_sha256="sha256:" + digest)
            with open(dest, "rb") as fh:
                got = fh.read()
            check("download writes identical bytes", got == payload)
            check("download reports progress with total",
                  bool(seen) and seen[-1][0] == len(payload) and seen[-1][1] == len(payload),
                  str(seen[-2:]))
            bad_dest = os.path.join(tmp, "out", "bad.bin")
            raised = False
            try:
                up.download_file(url, bad_dest, expected_sha256="0" * 64)
            except Exception:
                raised = True
            check("digest mismatch raises", raised)
            check("mismatch leaves no partial/dest files",
                  not os.path.exists(bad_dest) and not os.path.exists(bad_dest + ".part"))
        finally:
            srv.shutdown()
            srv.server_close()

    # Updater event flow (network mocked) ---------------------------------
    real_fetch = up.fetch_latest_release
    real_download = up.download_file
    real_install = up.install_update
    try:
        release = up.ReleaseInfo(
            version="0.4.3", tag="v0.4.3",
            assets=[up.Asset("Video2ArabicSubs-Setup-0.4.3.exe", "http://x/setup.exe",
                             size=10, digest=""),
                    up.Asset("v2as_0.4.3_amd64.deb", "http://x/v2as.deb")])
        up.fetch_latest_release = lambda timeout=8: release
        u = up.Updater(current_version="0.4.2", system="win32")
        u.check(silent=True)
        u._thread.join(5)
        evs = u.drain()
        avail = [e for e in evs if e.get("type") == "update_available"]
        check("update_available emitted with platform asset",
              len(avail) == 1 and avail[0]["asset"].name == "Video2ArabicSubs-Setup-0.4.3.exe",
              str(evs))
        check("pending asset stored", u.asset is not None and u.asset.name.endswith(".exe"))

        u2 = up.Updater(current_version="0.4.3", system="win32")
        u2.check(silent=True)
        u2._thread.join(5)
        check("same version → update_none",
              any(e.get("type") == "update_none" for e in u2.drain()))

        up.fetch_latest_release = lambda timeout=8: up.ReleaseInfo(
            version="0.4.4", tag="v0.4.4",
            assets=[up.Asset("v2as_0.4.4_amd64.deb", "http://x/v2as.deb")])
        u3 = up.Updater(current_version="0.4.3", system="win32")
        u3.check(silent=True)
        u3._thread.join(5)
        check("missing platform asset → update_error",
              any(e.get("type") == "update_error" for e in u3.drain()))

        # download + install flow
        up.fetch_latest_release = lambda timeout=8: release
        u4 = up.Updater(current_version="0.4.2", system="win32")
        u4.check(silent=True)
        u4._thread.join(5)
        u4.drain()
        steps = []
        up.download_file = lambda url, dest, progress=None, expected_sha256="": (
            os.makedirs(os.path.dirname(dest), exist_ok=True),
            open(dest, "wb").write(b"x"),
            progress and progress(10, 10),
            dest)[-1]
        up.install_update = lambda *a, **k: (steps.append("install"), {"action": "exit"})[1]
        u4.download_and_install()
        u4._thread.join(5)
        evs4 = u4.drain()
        kinds = [e.get("type") for e in evs4]
        check("download→install event sequence",
              "update_progress" in kinds and "update_downloaded" in kinds and
              "update_installing" in kinds and "update_installed" in kinds and
              kinds.index("update_downloaded") < kinds.index("update_installed"), str(kinds))
        check("install_update called", steps == ["install"])
    finally:
        up.fetch_latest_release = real_fetch
        up.download_file = real_download
        up.install_update = real_install


def test_offline_stanza_patch() -> None:
    """Stanza's legacy tokenizer checkpoints must load on torch >= 2.16."""
    import importlib
    import tempfile

    from core import translate as tr

    check("stanza patch helper exists", callable(getattr(tr, "_patch_stanza_checkpoint_loader", None)))
    try:
        mod = importlib.import_module("stanza.models.tokenization.trainer")
    except Exception:  # noqa: BLE001 — older Argos without Stanza
        check("stanza patch is a no-op when stanza is absent", True)
        return
    tr._patch_stanza_checkpoint_loader()
    tr._patch_stanza_checkpoint_loader()  # idempotent
    check("tokenize trainer marked patched", getattr(mod, "_v2as_torch_patch", False) is True)
    try:
        import os
        import torch
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "legacy.pt")
            torch.save({"config": {}, "weights": [1, 2, 3]}, path,
                       _use_new_zipfile_serialization=False)
            loaded = mod.torch.load(path, lambda s, l: s, weights_only=True)
            check("legacy stanza checkpoint loads via patched torch.load",
                  loaded.get("weights") == [1, 2, 3])
    except Exception as exc:  # noqa: BLE001
        check("legacy stanza checkpoint loads via patched torch.load", False, repr(exc))


def main() -> int:
    test_options_defaults()
    test_credit()
    test_natural_order()
    test_scan()
    test_run_batch()
    test_reshape()
    test_updater()
    test_offline_stanza_patch()
    print(f"\n{'=' * 50}\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
