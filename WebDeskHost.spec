# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building single-file All-in-One WebDeskHost.exe."""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all

SPEC_ROOT = Path(SPECPATH).resolve()

datas = [
    (str(SPEC_ROOT / "web"), "web"),
]
binaries = []
hiddenimports = [
    "PIL._tkinter_finder",
    "pystray._win32",
    "host_agent",
    "host_agent.gui",
    "host_agent.tray",
    "host_agent.single_instance",
    "host_agent.embedded_server",
    "host_agent.win_integration",
    "host_agent.file_transfer",
    "server",
    "server.main",
    "server.config",
    "server.registry",
    "uvicorn.logging",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan.on",
]

for pkg in (
    "av",
    "aiortc",
    "pylibsrtp",
    "pystray",
    "mss",
    "PIL",
    "cryptography",
    "cffi",
    "websockets",
    "aioice",
    "google_crc32c",
    "fastapi",
    "uvicorn",
    "starlette",
    "anyio",
    "pydantic",
    "pydantic_core",
    "h11",
    "host_agent",
    "server",
):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(pkg)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

# Deduplicate hiddenimports while preserving order
hiddenimports = list(dict.fromkeys(hiddenimports))

icon_path = SPEC_ROOT / "assets" / "webdesk.ico"

a = Analysis(
    [str(SPEC_ROOT / "scripts" / "run_host_exe.py")],
    pathex=[str(SPEC_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "httpx"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="WebDeskHost",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(icon_path) if icon_path.is_file() else None,
)
