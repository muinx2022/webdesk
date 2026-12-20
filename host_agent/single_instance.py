"""Windows single-instance named mutex guard for WebDesk Host Agent."""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes

ERROR_ALREADY_EXISTS = 183
DEFAULT_MUTEX_NAME = "Local\\WebDeskHostAgentSingleInstance"


class SingleInstanceGuard:
    """Prevents multiple GUI instances of WebDesk Host Agent via a Win32 named mutex."""

    def __init__(self, mutex_name: str = DEFAULT_MUTEX_NAME) -> None:
        self.mutex_name = mutex_name
        self.acquired = False
        self._handle: int | None = None

        if sys.platform == "win32":
            self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._kernel32.CreateMutexW.argtypes = [
                wintypes.LPVOID,
                wintypes.BOOL,
                wintypes.LPCWSTR,
            ]
            self._kernel32.CreateMutexW.restype = wintypes.HANDLE
            self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            self._kernel32.CloseHandle.restype = wintypes.BOOL
        else:
            self._kernel32 = None

    def acquire(self, timeout: float = 0.0, poll_interval: float = 0.1) -> bool:
        """Acquire the named mutex, optionally waiting up to timeout seconds for release."""
        if self.acquired:
            return True

        if sys.platform != "win32" or self._kernel32 is None:
            self.acquired = True
            return True

        wait_s = max(0.0, float(timeout))
        poll_s = max(0.005, float(poll_interval))
        deadline = time.monotonic() + wait_s

        while True:
            ctypes.set_last_error(0)
            handle = self._kernel32.CreateMutexW(None, False, self.mutex_name)
            last_error = ctypes.get_last_error()

            if not handle:
                self.acquired = False
                return False

            if last_error == ERROR_ALREADY_EXISTS:
                self._kernel32.CloseHandle(handle)
                self._handle = None
                self.acquired = False
                if wait_s <= 0.0:
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False
                time.sleep(min(poll_s, remaining))
                continue

            self._handle = int(handle)
            self.acquired = True
            return True

    def release(self) -> None:
        """Release the mutex handle if currently held."""
        if self._handle is not None and self._kernel32 is not None:
            try:
                self._kernel32.CloseHandle(wintypes.HANDLE(self._handle))
            finally:
                self._handle = None
        self.acquired = False

    def __enter__(self) -> SingleInstanceGuard:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()
