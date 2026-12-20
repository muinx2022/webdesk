"""Win32 SendInput mouse/keyboard injection and DPI-aware coordinate mapping."""

from __future__ import annotations

import ctypes
import logging
import math
import sys
import time
from collections.abc import Callable, Sequence
from ctypes import wintypes
from typing import Any

logger = logging.getLogger(__name__)

# Win32 INPUT types
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

# Win32 MOUSEINPUT flags
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

XBUTTON1 = 0x0001
XBUTTON2 = 0x0002

# Win32 KEYBDINPUT flags
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

# Win32 GetSystemMetrics indices
SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# Virtual-key constants used by special shortcuts and text injection
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_ESCAPE = 0x1B
VK_D = 0x44
VK_V = 0x56
VK_LWIN = 0x5B
VK_LSHIFT = 0xA0
VK_LCONTROL = 0xA2
VK_LMENU = 0xA4

# Win32 Clipboard constants
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

# Exact 64-bit compatible ULONG_PTR (8 bytes on x64, 4 bytes on x86)
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_input",)
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("_input", _INPUT_UNION),
    ]


# Mapping from browser KeyboardEvent.code -> (Win32 VK code, is_extended)
JS_CODE_TO_VK: dict[str, tuple[int, bool]] = {
    # Letters KeyA..KeyZ (0x41..0x5A)
    **{f"Key{chr(code)}": (code, False) for code in range(ord("A"), ord("Z") + 1)},
    # Top-row digits Digit0..Digit9 (0x30..0x39)
    **{f"Digit{n}": (0x30 + n, False) for n in range(10)},
    # Function keys F1..F12 (0x70..0x7B)
    **{f"F{n}": (0x6F + n, False) for n in range(1, 13)},
    # Core control & whitespace keys
    "Enter": (0x0D, False),
    "Escape": (0x1B, False),
    "Backspace": (0x08, False),
    "Tab": (0x09, False),
    "Space": (0x20, False),
    # Modifiers & locks
    "ShiftLeft": (0xA0, False),
    "ShiftRight": (0xA1, False),
    "ControlLeft": (0xA2, False),
    "ControlRight": (0xA3, True),
    "AltLeft": (0xA4, False),
    "AltRight": (0xA5, True),
    "MetaLeft": (0x5B, True),
    "MetaRight": (0x5C, True),
    "ContextMenu": (0x5D, True),
    "CapsLock": (0x14, False),
    # Navigation & editing (extended keys)
    "ArrowLeft": (0x25, True),
    "ArrowUp": (0x26, True),
    "ArrowRight": (0x27, True),
    "ArrowDown": (0x28, True),
    "Insert": (0x2D, True),
    "Delete": (0x2E, True),
    "Home": (0x24, True),
    "End": (0x23, True),
    "PageUp": (0x21, True),
    "PageDown": (0x22, True),
    # System keys
    "PrintScreen": (0x2C, True),
    "ScrollLock": (0x91, False),
    "Pause": (0x13, False),
    # US QWERTY punctuation
    "Minus": (0xBD, False),
    "Equal": (0xBB, False),
    "BracketLeft": (0xDB, False),
    "BracketRight": (0xDD, False),
    "Backslash": (0xDC, False),
    "IntlBackslash": (0xE2, False),
    "Semicolon": (0xBA, False),
    "Quote": (0xDE, False),
    "Backquote": (0xC0, False),
    "Comma": (0xBC, False),
    "Period": (0xBE, False),
    "Slash": (0xBF, False),
    # Numpad
    **{f"Numpad{n}": (0x60 + n, False) for n in range(10)},
    "NumpadMultiply": (0x6A, False),
    "NumpadAdd": (0x6B, False),
    "NumpadSubtract": (0x6D, False),
    "NumpadDecimal": (0x6E, False),
    "NumpadDivide": (0x6F, True),
    "NumpadEnter": (0x0D, True),
    "NumLock": (0x90, False),
}

_BUTTON_SPECS: dict[str | int, tuple[str, int, int, int]] = {
    0: ("left", MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, 0),
    "left": ("left", MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, 0),
    1: ("middle", MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, 0),
    "middle": ("middle", MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, 0),
    2: ("right", MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, 0),
    "right": ("right", MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, 0),
    3: ("x1", MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, XBUTTON1),
    "x1": ("x1", MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, XBUTTON1),
    "back": ("x1", MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, XBUTTON1),
    4: ("x2", MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, XBUTTON2),
    "x2": ("x2", MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, XBUTTON2),
    "forward": ("x2", MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, XBUTTON2),
}


def enable_dpi_awareness() -> bool:
    """Enable Per-Monitor v2 DPI awareness on Windows (safe no-op on other OSes)."""
    if sys.platform != "win32":
        return False

    try:
        user32 = ctypes.windll.user32
    except AttributeError:
        return False

    # Try DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 (-4) first.
    set_context = getattr(user32, "SetProcessDpiAwarenessContext", None)
    if set_context is not None:
        try:
            set_context.argtypes = [ctypes.c_void_p]
            set_context.restype = ctypes.c_int
            if set_context(ctypes.c_void_p(-4)):
                return True
            # ERROR_ACCESS_DENIED (5) means DPI awareness was already locked for this process.
            if ctypes.windll.kernel32.GetLastError() == 5:
                return True
        except Exception as exc:
            logger.debug("SetProcessDpiAwarenessContext failed: %s", exc)

    set_aware = getattr(user32, "SetProcessDPIAware", None)
    if set_aware is not None:
        try:
            set_aware.restype = ctypes.c_int
            return bool(set_aware())
        except Exception as exc:
            logger.debug("SetProcessDPIAware failed: %s", exc)

    return False


def get_primary_monitor_rect() -> dict[str, int]:
    """Query primary monitor dimensions via Win32 GetSystemMetrics."""
    if sys.platform != "win32":
        return {"left": 0, "top": 0, "width": 1920, "height": 1080}
    user32 = ctypes.windll.user32
    return {
        "left": 0,
        "top": 0,
        "width": max(1, int(user32.GetSystemMetrics(SM_CXSCREEN))),
        "height": max(1, int(user32.GetSystemMetrics(SM_CYSCREEN))),
    }


def get_virtual_desktop_rect() -> dict[str, int]:
    """Query full virtual desktop bounds via Win32 GetSystemMetrics."""
    if sys.platform != "win32":
        return {"left": 0, "top": 0, "width": 1920, "height": 1080}
    user32 = ctypes.windll.user32
    return {
        "left": int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN)),
        "top": int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN)),
        "width": max(1, int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))),
        "height": max(1, int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))),
    }


def _clamp01(value: float) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(numeric):
        return 0.0
    if numeric <= 0.0:
        return 0.0
    if numeric >= 1.0:
        return 1.0
    return numeric


def normalized_to_virtual_desktop(
    nx: float,
    ny: float,
    monitor_rect: dict[str, int],
    virtual_rect: dict[str, int],
) -> tuple[int, int]:
    """Map normalized [0, 1] monitor coordinates to Win32 [0, 65535] virtual desktop units."""
    nx_clamped = _clamp01(nx)
    ny_clamped = _clamp01(ny)

    mon_left = int(monitor_rect["left"])
    mon_top = int(monitor_rect["top"])
    mon_w = max(1, int(monitor_rect["width"]))
    mon_h = max(1, int(monitor_rect["height"]))

    virt_left = int(virtual_rect["left"])
    virt_top = int(virtual_rect["top"])
    virt_w = max(1, int(virtual_rect["width"]))
    virt_h = max(1, int(virtual_rect["height"]))

    px = mon_left + nx_clamped * max(0, mon_w - 1)
    py = mon_top + ny_clamped * max(0, mon_h - 1)

    if virt_w <= 1:
        abs_x = 0
    else:
        abs_x = int(round(((px - virt_left) / float(virt_w - 1)) * 65535.0))

    if virt_h <= 1:
        abs_y = 0
    else:
        abs_y = int(round(((py - virt_top) / float(virt_h - 1)) * 65535.0))

    abs_x = max(0, min(65535, abs_x))
    abs_y = max(0, min(65535, abs_y))
    return abs_x, abs_y


if sys.platform == "win32":
    _USER32_INPUT = ctypes.WinDLL("user32", use_last_error=True)
    _USER32_INPUT.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    _USER32_INPUT.SendInput.restype = wintypes.UINT
else:
    _USER32_INPUT = None


def set_windows_clipboard_text(text: str) -> bool:
    """Copy Unicode text onto the Windows clipboard as CF_UNICODETEXT."""
    if sys.platform != "win32" or not isinstance(text, str):
        return False

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    raw = text.encode("utf-16-le") + b"\x00\x00"
    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
    if not hmem:
        return False

    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        kernel32.GlobalFree(hmem)
        return False

    try:
        ctypes.memmove(ptr, raw, len(raw))
    finally:
        kernel32.GlobalUnlock(hmem)

    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)

    if not opened:
        kernel32.GlobalFree(hmem)
        return False

    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            return False
        # Clipboard now owns hmem; do not GlobalFree after successful SetClipboardData.
        return True
    finally:
        user32.CloseClipboard()


def _default_send_input(inputs: Sequence[INPUT]) -> int:
    if sys.platform != "win32" or _USER32_INPUT is None or not inputs:
        return 0
    arr = (INPUT * len(inputs))(*inputs)
    ctypes.set_last_error(0)
    sent = int(_USER32_INPUT.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))
    if sent == 0:
        err = ctypes.get_last_error()
        logger.warning(
            "SendInput dispatched 0 of %d events (win32_error=%d)",
            len(inputs),
            err,
        )
    return sent


def _map_vk_to_scancode(vk: int) -> int:
    if sys.platform != "win32":
        return 0
    try:
        return int(ctypes.windll.user32.MapVirtualKeyW(vk, 0)) & 0xFF
    except Exception:
        return 0


class Win32InputInjector:
    """Injects mouse and keyboard events into Windows via SendInput."""

    def __init__(
        self,
        *,
        monitor_rect: dict[str, int] | Callable[[], dict[str, int]] | None = None,
        virtual_rect: dict[str, int] | Callable[[], dict[str, int]] | None = None,
        send_input_fn: Callable[[list[INPUT]], int] | None = None,
        clipboard_setter: Callable[[str], bool] | None = None,
    ) -> None:
        self._monitor_rect_src = monitor_rect
        self._virtual_rect_src = virtual_rect
        self._send_input_fn = send_input_fn or _default_send_input
        self._clipboard_setter = clipboard_setter or set_windows_clipboard_text
        self.pressed_buttons: set[str] = set()
        self.pressed_keys: set[int] = set()
        self._pressed_key_extended: dict[int, bool] = {}
        self.last_send_blocked: bool = False

    def _get_monitor_rect(self) -> dict[str, int]:
        if callable(self._monitor_rect_src):
            return self._monitor_rect_src()
        if isinstance(self._monitor_rect_src, dict):
            return self._monitor_rect_src
        return get_primary_monitor_rect()

    def _get_virtual_rect(self) -> dict[str, int]:
        if callable(self._virtual_rect_src):
            return self._virtual_rect_src()
        if isinstance(self._virtual_rect_src, dict):
            return self._virtual_rect_src
        return get_virtual_desktop_rect()

    def _dispatch(self, inputs: list[INPUT]) -> int:
        if not inputs:
            return 0
        sent = int(self._send_input_fn(inputs))
        self.last_send_blocked = sent == 0
        return sent

    def _make_mouse_input(
        self,
        *,
        dx: int = 0,
        dy: int = 0,
        mouse_data: int = 0,
        flags: int = 0,
    ) -> INPUT:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi.dx = dx
        inp.mi.dy = dy
        inp.mi.mouseData = ctypes.c_uint32(mouse_data).value
        inp.mi.dwFlags = flags
        inp.mi.time = 0
        inp.mi.dwExtraInfo = 0
        return inp

    def _make_key_input(self, vk: int, *, is_extended: bool = False, key_up: bool = False) -> INPUT:
        flags = 0
        if is_extended:
            flags |= KEYEVENTF_EXTENDEDKEY
        if key_up:
            flags |= KEYEVENTF_KEYUP

        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki.wVk = vk
        inp.ki.wScan = _map_vk_to_scancode(vk)
        inp.ki.dwFlags = flags
        inp.ki.time = 0
        inp.ki.dwExtraInfo = 0
        return inp

    def _resolve_button(self, button: str | int) -> tuple[str, int, int, int] | None:
        key: str | int = button.lower() if isinstance(button, str) else button
        spec = _BUTTON_SPECS.get(key)
        if spec is None:
            logger.debug("Ignoring unknown mouse button %r", button)
        return spec

    def mouse_move(self, nx: float, ny: float) -> int:
        abs_x, abs_y = normalized_to_virtual_desktop(
            nx, ny, self._get_monitor_rect(), self._get_virtual_rect()
        )
        inp = self._make_mouse_input(
            dx=abs_x,
            dy=abs_y,
            flags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
        )
        return self._dispatch([inp])

    def mouse_down(
        self,
        button: str | int = "left",
        nx: float | None = None,
        ny: float | None = None,
    ) -> int:
        spec = self._resolve_button(button)
        if spec is None:
            return 0
        canonical_name, down_flag, _up_flag, mouse_data = spec

        dx = 0
        dy = 0
        flags = down_flag
        if nx is not None and ny is not None:
            dx, dy = normalized_to_virtual_desktop(
                nx, ny, self._get_monitor_rect(), self._get_virtual_rect()
            )
            flags |= MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK

        self.pressed_buttons.add(canonical_name)
        return self._dispatch([self._make_mouse_input(dx=dx, dy=dy, mouse_data=mouse_data, flags=flags)])

    def mouse_up(
        self,
        button: str | int = "left",
        nx: float | None = None,
        ny: float | None = None,
    ) -> int:
        spec = self._resolve_button(button)
        if spec is None:
            return 0
        canonical_name, _down_flag, up_flag, mouse_data = spec

        dx = 0
        dy = 0
        flags = up_flag
        if nx is not None and ny is not None:
            dx, dy = normalized_to_virtual_desktop(
                nx, ny, self._get_monitor_rect(), self._get_virtual_rect()
            )
            flags |= MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK

        self.pressed_buttons.discard(canonical_name)
        return self._dispatch([self._make_mouse_input(dx=dx, dy=dy, mouse_data=mouse_data, flags=flags)])

    def mouse_wheel(self, dx: float = 0.0, dy: float = 0.0) -> int:
        inputs: list[INPUT] = []

        if dy:
            # dy uses Win32 WHEEL_DELTA convention directly (+120 = scroll up, -120 = scroll down).
            v_delta = int(round(float(dy)))
            if v_delta == 0:
                v_delta = 1 if dy > 0 else -1
            inputs.append(self._make_mouse_input(mouse_data=v_delta, flags=MOUSEEVENTF_WHEEL))

        if dx:
            h_delta = int(round(float(dx)))
            if h_delta == 0:
                h_delta = 1 if dx > 0 else -1
            inputs.append(self._make_mouse_input(mouse_data=h_delta, flags=MOUSEEVENTF_HWHEEL))

        return self._dispatch(inputs)

    def key_down(self, code: str) -> bool:
        mapping = JS_CODE_TO_VK.get(code)
        if mapping is None:
            logger.debug("Unmapped key_down code %r", code)
            return False
        vk, is_extended = mapping
        self.pressed_keys.add(vk)
        self._pressed_key_extended[vk] = is_extended
        self._dispatch([self._make_key_input(vk, is_extended=is_extended, key_up=False)])
        return True

    def key_up(self, code: str) -> bool:
        mapping = JS_CODE_TO_VK.get(code)
        if mapping is None:
            logger.debug("Unmapped key_up code %r", code)
            return False
        vk, is_extended = mapping
        self.pressed_keys.discard(vk)
        self._pressed_key_extended.pop(vk, None)
        self._dispatch([self._make_key_input(vk, is_extended=is_extended, key_up=True)])
        return True

    def special_key(self, action: str) -> bool:
        """Execute a predefined system shortcut combo on the host."""
        normalized = str(action or "").strip().lower()
        inputs: list[INPUT] = []

        if normalized == "win":
            inputs = [
                self._make_key_input(VK_LWIN, is_extended=True, key_up=False),
                self._make_key_input(VK_LWIN, is_extended=True, key_up=True),
            ]
        elif normalized == "alt_tab":
            inputs = [
                self._make_key_input(VK_LMENU, is_extended=False, key_up=False),
                self._make_key_input(VK_TAB, is_extended=False, key_up=False),
                self._make_key_input(VK_TAB, is_extended=False, key_up=True),
                self._make_key_input(VK_LMENU, is_extended=False, key_up=True),
            ]
        elif normalized == "task_manager":
            inputs = [
                self._make_key_input(VK_LCONTROL, is_extended=False, key_up=False),
                self._make_key_input(VK_LSHIFT, is_extended=False, key_up=False),
                self._make_key_input(VK_ESCAPE, is_extended=False, key_up=False),
                self._make_key_input(VK_ESCAPE, is_extended=False, key_up=True),
                self._make_key_input(VK_LSHIFT, is_extended=False, key_up=True),
                self._make_key_input(VK_LCONTROL, is_extended=False, key_up=True),
            ]
        elif normalized == "show_desktop":
            inputs = [
                self._make_key_input(VK_LWIN, is_extended=True, key_up=False),
                self._make_key_input(VK_D, is_extended=False, key_up=False),
                self._make_key_input(VK_D, is_extended=False, key_up=True),
                self._make_key_input(VK_LWIN, is_extended=True, key_up=True),
            ]
        else:
            logger.debug("Unknown special_key action %r", action)
            return False

        self._dispatch(inputs)
        return True

    def type_text(self, text: str) -> int:
        """Inject arbitrary Unicode text via Win32 KEYEVENTF_UNICODE events."""
        if not isinstance(text, str) or not text:
            return 0

        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        inputs: list[INPUT] = []

        for ch in normalized:
            if ch == "\n":
                inputs.append(self._make_key_input(VK_RETURN, is_extended=False, key_up=False))
                inputs.append(self._make_key_input(VK_RETURN, is_extended=False, key_up=True))
            elif ch == "\t":
                inputs.append(self._make_key_input(VK_TAB, is_extended=False, key_up=False))
                inputs.append(self._make_key_input(VK_TAB, is_extended=False, key_up=True))
            else:
                encoded = ch.encode("utf-16-le")
                for offset in range(0, len(encoded), 2):
                    code_unit = int.from_bytes(encoded[offset : offset + 2], "little")
                    down_inp = INPUT()
                    down_inp.type = INPUT_KEYBOARD
                    down_inp.ki.wVk = 0
                    down_inp.ki.wScan = code_unit
                    down_inp.ki.dwFlags = KEYEVENTF_UNICODE
                    down_inp.ki.time = 0
                    down_inp.ki.dwExtraInfo = 0
                    inputs.append(down_inp)

                    up_inp = INPUT()
                    up_inp.type = INPUT_KEYBOARD
                    up_inp.ki.wVk = 0
                    up_inp.ki.wScan = code_unit
                    up_inp.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
                    up_inp.ki.time = 0
                    up_inp.ki.dwExtraInfo = 0
                    inputs.append(up_inp)

        total_dispatched = 0
        any_blocked = False
        chunk_size = 256
        for start in range(0, len(inputs), chunk_size):
            sent = self._dispatch(inputs[start : start + chunk_size])
            if sent == 0:
                any_blocked = True
            total_dispatched += sent
        self.last_send_blocked = any_blocked
        return total_dispatched

    def paste_text(self, text: str) -> int:
        """Set host clipboard to text and inject Ctrl+V, falling back to type_text on failure."""
        if not isinstance(text, str) or not text:
            return 0

        try:
            clipboard_ok = bool(self._clipboard_setter(text))
        except Exception as exc:
            logger.debug("Clipboard setter failed (%s); falling back to type_text", exc)
            clipboard_ok = False

        if not clipboard_ok:
            return self.type_text(text)

        inputs = [
            self._make_key_input(VK_LCONTROL, is_extended=False, key_up=False),
            self._make_key_input(VK_V, is_extended=False, key_up=False),
            self._make_key_input(VK_V, is_extended=False, key_up=True),
            self._make_key_input(VK_LCONTROL, is_extended=False, key_up=True),
        ]
        return self._dispatch(inputs)

    def release_all(self) -> None:
        """Release every currently held keyboard key and mouse button."""
        inputs: list[INPUT] = []

        for vk in list(self.pressed_keys):
            is_ext = self._pressed_key_extended.get(vk, False)
            inputs.append(self._make_key_input(vk, is_extended=is_ext, key_up=True))
        self.pressed_keys.clear()
        self._pressed_key_extended.clear()

        for btn in list(self.pressed_buttons):
            spec = _BUTTON_SPECS.get(btn)
            if spec is not None:
                _name, _down, up_flag, mouse_data = spec
                inputs.append(self._make_mouse_input(mouse_data=mouse_data, flags=up_flag))
        self.pressed_buttons.clear()

        if inputs:
            self._dispatch(inputs)

    def handle_event(self, payload: dict[str, Any]) -> None:
        """Dispatch a decoded DataChannel control event dictionary."""
        if not isinstance(payload, dict):
            return

        ev_type = payload.get("type")
        if ev_type == "mouse_move":
            nx = payload.get("x", payload.get("nx"))
            ny = payload.get("y", payload.get("ny"))
            if nx is not None and ny is not None:
                self.mouse_move(float(nx), float(ny))
        elif ev_type == "mouse_down":
            btn = payload.get("button", "left")
            nx = payload.get("x", payload.get("nx"))
            ny = payload.get("y", payload.get("ny"))
            self.mouse_down(
                btn,
                float(nx) if nx is not None else None,
                float(ny) if ny is not None else None,
            )
        elif ev_type == "mouse_up":
            btn = payload.get("button", "left")
            nx = payload.get("x", payload.get("nx"))
            ny = payload.get("y", payload.get("ny"))
            self.mouse_up(
                btn,
                float(nx) if nx is not None else None,
                float(ny) if ny is not None else None,
            )
        elif ev_type in ("wheel", "mouse_wheel"):
            dx = float(payload.get("dx", payload.get("deltaX", payload.get("delta_x", 0.0))) or 0.0)
            dy = float(payload.get("dy", payload.get("deltaY", payload.get("delta_y", 0.0))) or 0.0)
            self.mouse_wheel(dx, dy)
        elif ev_type == "key_down":
            code = payload.get("code")
            if isinstance(code, str):
                self.key_down(code)
        elif ev_type == "key_up":
            code = payload.get("code")
            if isinstance(code, str):
                self.key_up(code)
        elif ev_type == "special_key":
            action = payload.get("action", payload.get("key"))
            if isinstance(action, str):
                self.special_key(action)
        elif ev_type == "type_text":
            text = payload.get("text")
            if isinstance(text, str) and text:
                self.type_text(text)
        elif ev_type == "paste_text":
            text = payload.get("text")
            if isinstance(text, str) and text:
                self.paste_text(text)
        elif ev_type == "release_all":
            self.release_all()
        else:
            logger.debug("Unhandled DataChannel input event: %r", ev_type)
