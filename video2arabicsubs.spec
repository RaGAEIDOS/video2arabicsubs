# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec — Video2ArabicSubs desktop app (Windows).
#
#   pip install -r requirements-build.txt
#   pyinstaller --clean video2arabicsubs.spec
#
# Built as ONEDIR (dist/Video2ArabicSubs/…): the app bundles torch/whisper,
# so a onefile build would unpack gigabytes on every start. The NSIS
# installer (installer.nsi) packages that folder.

block_cipher = None

from PyInstaller.utils.hooks import collect_data_files

# Package data files MUST be listed explicitly: PyInstaller only traces
# Python imports. Whisper loads these at runtime relative to its package
# folder — without them transcribing fails with
# ``FileNotFoundError: .../whisper/assets/mel_filters.npz``:
#   • whisper/assets/mel_filters.npz (mel filterbank)
#   • whisper/assets/gpt2.tiktoken, multilingual.tiktoken (vocabularies)
#   • whisper/normalizers/english.json
datas = [
    ("img", "img"),
    ("requirements.txt", "."),
    # Static assets of the modern web UI hosted in the desktop window
    ("web/static", "web/static"),
    *collect_data_files("whisper"),
]

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=[
        # runtime deps
        "whisper",
        "deep_translator",
        "moviepy",
        "imageio_ffmpeg",
        "pysrt",
        "pystray",
        "PIL",
        "PIL._tkinter_finder",
        "argostranslate",
        # application (modular, one macro per file)
        "app",
        "app.gui",
        "app.webview_app",
        "app.processor",
        "app.updater",
        "app.widgets",
        "app.theme",
        "app.i18n",
        "core",
        "core.pipeline",
        "core.batch",
        "core.credit",
        "core.models",
        "core.subtitles",
        "core.audio",
        "core.transcribe",
        "core.translate",
        "core.youtube",
        # modern desktop window: FastAPI backend + pywebview shell + YouTube
        "web",
        "web.main",
        "web.jobs",
        "web.schemas",
        "web.updates",
        "fastapi",
        "starlette",
        "uvicorn",
        "uvicorn.logging",
        "uvicorn.loops",
        "uvicorn.loops.auto",
        "uvicorn.protocols",
        "uvicorn.protocols.http",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.http.h11_impl",
        "uvicorn.protocols.websockets",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan",
        "uvicorn.lifespan.on",
        "anyio",
        "multipart",
        "python_multipart",
        "webview",
        "webview.platforms.winforms",
        "webview.platforms.edgechromium",
        "clr",
        "pythonnet",
        "clr_loader",
        "yt_dlp",
        "youtube_transcript_api",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # build tooling
        "pytest",
        # the desktop window is WebView2 (Windows) / Tk fallback; pywebview's
        # optional Qt bindings must never be bundled even if installed on the
        # build machine (they would bloat the installer by ~100 MB)
        "PyQt5",
        "PyQt6",
        "PySide2",
        "PySide6",
        "qtpy",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Video2ArabicSubs",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="img/first-logo-design.png",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Video2ArabicSubs",
)
