"""Windows OS integration helpers (elevation check, Run as Admin, Auto-Start, Explorer)."""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from ctypes import wintypes
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "WebDeskHost"


def is_running_as_admin() -> bool:
    """Return True if the current Windows process holds administrator privileges."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def build_launch_target(
    extra_args: Sequence[str] = (),
    *,
    prefer_windowless: bool = True,
) -> tuple[str, str, str]:
    """Return (executable, params_cmdline, working_dir) for relaunching WebDesk Host."""
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        params = subprocess.list2cmdline(list(extra_args))
        return str(exe_path), params, str(exe_path.parent)

    py_path = Path(sys.executable).resolve()
    if prefer_windowless:
        pythonw = py_path.with_name("pythonw.exe")
        if pythonw.is_file():
            py_path = pythonw

    project_root = Path(__file__).resolve().parent.parent
    script_path = (project_root / "scripts" / "run_host_exe.py").resolve()
    params = subprocess.list2cmdline([str(script_path), *extra_args])
    return str(py_path), params, str(project_root)


def build_autostart_command(extra_args: Sequence[str] = ("--start-minimized",)) -> str:
    """Build the quoted HKCU Run command line for launching WebDesk Host at sign-in."""
    exe, params, _cwd = build_launch_target(extra_args, prefer_windowless=True)
    return f'"{exe}" {params}'.strip()


def _resolve_winreg(reg_module: Any) -> Any:
    if reg_module is not None:
        return reg_module
    if sys.platform != "win32":
        return None
    import winreg

    return winreg


def is_autostart_enabled(*, reg_module: Any = None) -> bool:
    """Return True when the HKCU Run value for WebDeskHost is set to a non-empty string."""
    winreg = _resolve_winreg(reg_module)
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            RUN_REG_PATH,
            0,
            winreg.KEY_READ,
        ) as key:
            value, _reg_type = winreg.QueryValueEx(key, RUN_VALUE_NAME)
        return isinstance(value, str) and bool(value.strip())
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.debug("Failed to read autostart registry value: %s", exc)
        return False


def set_autostart_enabled(
    enabled: bool,
    *,
    command: str | None = None,
    reg_module: Any = None,
) -> bool:
    """Enable or disable launching WebDeskHost on Windows user sign-in (HKCU Run)."""
    winreg = _resolve_winreg(reg_module)
    if winreg is None:
        return False

    if enabled:
        cmd = command if command is not None else build_autostart_command()
        try:
            create_key = getattr(winreg, "CreateKeyEx", None)
            if create_key is not None:
                key_cm = create_key(
                    winreg.HKEY_CURRENT_USER,
                    RUN_REG_PATH,
                    0,
                    winreg.KEY_SET_VALUE,
                )
            else:
                key_cm = winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    RUN_REG_PATH,
                    0,
                    winreg.KEY_SET_VALUE,
                )
            with key_cm as key:
                winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
            return True
        except OSError as exc:
            logger.warning("Failed to enable autostart in registry: %s", exc)
            return False

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            RUN_REG_PATH,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            try:
                winreg.DeleteValue(key, RUN_VALUE_NAME)
            except FileNotFoundError:
                return True
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        logger.warning("Failed to disable autostart in registry: %s", exc)
        return False


def relaunch_as_admin(
    extra_args: Sequence[str] = ("--wait-for-mutex", "10"),
    *,
    shell_execute_fn: Callable[..., int] | None = None,
) -> bool:
    """Request UAC elevation via ShellExecuteW('runas'). Returns True if user approved UAC."""
    exe, params, cwd = build_launch_target(extra_args, prefer_windowless=True)
    if shell_execute_fn is not None:
        try:
            ret = shell_execute_fn(None, "runas", exe, params or None, cwd, 1)
            return int(ret or 0) > 32
        except Exception as exc:
            logger.warning("Elevated relaunch callback failed: %s", exc)
            return False

    if sys.platform != "win32":
        return False

    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteW.argtypes = [
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_int,
        ]
        # Pointer-sized signed integer prevents 64-bit HINSTANCE truncation.
        shell32.ShellExecuteW.restype = ctypes.c_ssize_t
        ret = shell32.ShellExecuteW(None, "runas", exe, params or None, cwd, 1)
        return int(ret or 0) > 32
    except Exception as exc:
        logger.warning("Failed to relaunch as administrator: %s", exc)
        return False


def open_folder_in_explorer(folder: Path | str) -> bool:
    """Create the target folder if missing and open it in Windows File Explorer."""
    target = Path(folder).expanduser()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Failed to create folder %s: %s", target, exc)
        return False

    if sys.platform != "win32":
        return False

    try:
        os.startfile(str(target))  # type: ignore[attr-defined]
        return True
    except OSError as exc:
        logger.warning("Failed to open folder %s in Explorer: %s", target, exc)
        return False
