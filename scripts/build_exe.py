"""Build script for producing single-file dist/WebDeskHost.exe via PyInstaller."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from host_agent.tray import generate_ico_file  # noqa: E402


def main() -> int:
    ico_path = PROJECT_ROOT / "assets" / "webdesk.ico"
    generated_ico = generate_ico_file(ico_path)
    print(f"Generated application icon: {generated_ico}")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--clean",
        "--noconfirm",
        "WebDeskHost.spec",
    ]
    print(f"Running: {' '.join(cmd)}")
    subprocess.run(cmd, cwd=PROJECT_ROOT, check=True)

    exe_path = PROJECT_ROOT / "dist" / "WebDeskHost.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(f"Expected built executable at {exe_path}, but it was not found.")

    size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"Build succeeded: {exe_path} ({size_mb:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
