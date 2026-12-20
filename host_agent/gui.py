"""Dark-themed Tkinter Desktop GUI with System Tray & Embedded Server for WebDesk."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from collections.abc import Sequence
from ctypes import wintypes
from typing import Any
from urllib.parse import urlsplit

from PIL import ImageTk

from .config import HostConfig, _sanitize_alias, default_transfers_dir
from .embedded_server import EmbeddedServerController
from .rtc_host import (
    DEFAULT_CONSENT_TIMEOUT,
    RTCHostAgent,
    derive_viewer_url,
    is_local_signaling_url,
    normalize_signaling_url,
)
from .tray import HostTrayController, create_tray_image
from .win_integration import (
    is_autostart_enabled,
    is_running_as_admin,
    open_folder_in_explorer,
    relaunch_as_admin,
    set_autostart_enabled,
)

logger = logging.getLogger(__name__)

# Dark slate theme palette
BG_ROOT = "#0f172a"
BG_CARD = "#1e293b"
BG_INPUT = "#0b1220"
BORDER_SUBTLE = "#334155"
FG_TEXT = "#f8fafc"
FG_MUTED = "#94a3b8"
ACCENT_BLUE = "#3b82f6"
ACCENT_BLUE_HOVER = "#2563eb"
STATUS_GREEN = "#10b981"
STATUS_AMBER = "#f59e0b"
STATUS_RED = "#ef4444"
STATUS_RED_HOVER = "#dc2626"
BTN_SECONDARY = "#334155"
BTN_SECONDARY_HOVER = "#475569"

_HWND_TOPMOST = -1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_SHOWWINDOW = 0x0040


def _bring_window_topmost_win32(win: tk.Toplevel) -> None:
    """Force a Tk Toplevel to the Win32 topmost Z-order even when root is hidden."""
    if sys.platform != "win32":
        return
    try:
        frame_hex = win.wm_frame()
        hwnd = int(frame_hex, 16) if frame_hex and frame_hex != "0x0" else win.winfo_id()
        user32 = ctypes.windll.user32
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.SetWindowPos(
            wintypes.HWND(hwnd),
            wintypes.HWND(_HWND_TOPMOST),
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW,
        )
    except Exception:
        pass


class WebDeskHostGUI:
    """Thread-safe Tkinter interface wrapping RTCHostAgent, Tray, and Embedded Server."""

    def __init__(
        self,
        config: HostConfig,
        *,
        quality: str = "high",
        auto_accept: bool = False,
        consent_timeout: float = DEFAULT_CONSENT_TIMEOUT,
        start_minimized: bool = False,
        enable_tray: bool = True,
        embedded_server: EmbeddedServerController | None = None,
        run_embedded_server: bool | None = None,
        cli_port_overridden: bool = False,
        relaunch_args: Sequence[str] | None = None,
    ) -> None:
        self.config = config
        self.quality = quality
        self.auto_accept = auto_accept
        self.consent_timeout = consent_timeout
        self.start_minimized = start_minimized
        self.enable_tray = enable_tray
        self._cli_port_overridden = cli_port_overridden
        self._relaunch_args: list[str] = list(relaunch_args) if relaunch_args is not None else []

        self._embedded_server = embedded_server or EmbeddedServerController(
            port=config.embedded_server_port
        )
        self._run_embedded_server = (
            bool(config.embedded_server_enabled)
            if run_embedded_server is None
            else bool(run_embedded_server)
        )

        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._loop = asyncio.new_event_loop()
        self._agent_task: asyncio.Task[None] | None = None
        self._thread: threading.Thread | None = None
        self._closing = False

        self._active_consent_dialogs: dict[str, tuple[tk.Toplevel, Any]] = {}
        self._pending_requests_info: dict[str, tuple[str, str]] = {}
        self._consent_cascade_seq = 0
        self._pending_resolve_fn: Any | None = None
        self._copy_reset_after_id: str | None = None
        self._copy_link_reset_after_id: str | None = None
        self._alias_reset_after_id: str | None = None
        self._window_icon_photo: Any | None = None

        self._tray_status = "connecting"
        self._tray_active_session = False
        self._tray_active_session_count = 0
        self._tray_detail = self.config.server_url
        self._first_hide_notified = False
        self._is_admin = is_running_as_admin()
        self._relaunching_admin = False
        self._run_admin_btn: tk.Button | None = None

        self.agent = RTCHostAgent(
            config,
            quality=quality,
            auto_accept=auto_accept,
            consent_timeout=consent_timeout,
            on_status_change=self._handle_status_change,
            on_session_change=self._handle_session_change,
            on_consent_request=self._handle_consent_request,
            on_consent_cancelled=self._handle_consent_cancelled,
        )

        self.root = tk.Tk()
        try:
            raw_dpi = float(self.root.winfo_fpixels("1i"))
            self._dpi_scale = min(2.5, max(1.0, raw_dpi / 96.0))
        except Exception:
            self._dpi_scale = 1.0

        self.root.title("WebDesk Host")
        self.root.configure(bg=BG_ROOT)

        try:
            self._window_icon_photo = ImageTk.PhotoImage(
                create_tray_image("connected", size=64)
            )
            self.root.iconphoto(True, self._window_icon_photo)
        except Exception as exc:
            logger.debug("Skipping Tk window icon setup: %s", exc)

        self._tray: HostTrayController | None = None
        if self.enable_tray:
            self._tray = HostTrayController(
                desk_id_getter=lambda: self.config.formatted_desk_id,
                on_open=lambda: self._ui_queue.put(("show_window", None)),
                on_copy_id=lambda: self._ui_queue.put(("copy_id", None)),
                on_disconnect_session=lambda: self._ui_queue.put(("disconnect_session", None)),
                on_quit=lambda: self._ui_queue.put(("quit", None)),
                web_url_getter=self._get_display_viewer_url,
                on_open_browser=lambda: self._ui_queue.put(("open_browser", None)),
                on_copy_web_link=lambda: self._ui_queue.put(("copy_web_link", None)),
                autostart_getter=self._get_autostart_state,
                on_toggle_autostart=lambda: self._ui_queue.put(("toggle_autostart", None)),
                on_open_transfers=lambda: self._ui_queue.put(("open_transfers", None)),
            )
            self.root.protocol("WM_DELETE_WINDOW", self._hide_to_tray)
        else:
            self.root.protocol("WM_DELETE_WINDOW", self._quit_app)

        self._build_ui()
        self._apply_dpi_window_geometry()

    def _px(self, logical_px: int) -> int:
        """Scale logical pixels by the active display DPI factor."""
        return int(round(logical_px * self._dpi_scale))

    def _apply_dpi_window_geometry(self) -> None:
        self.root.update_idletasks()
        target_w = max(self._px(480), self.root.winfo_reqwidth() + self._px(24))
        max_h = max(self._px(540), int(self.root.winfo_screenheight() * 0.88))
        target_h = min(max(self._px(660), self.root.winfo_reqheight() + self._px(36)), max_h)
        self.root.geometry(f"{target_w}x{target_h}")
        self.root.minsize(
            min(target_w, self._px(440)),
            min(target_h, self._px(540)),
        )

    def _ensure_root_fits_content(self) -> None:
        self.root.update_idletasks()
        req_h = self.root.winfo_reqheight() + self._px(16)
        cap_w = max(self._px(480), int(self.root.winfo_screenwidth() * 0.90))
        cur_w = min(max(self.root.winfo_width(), self.root.winfo_reqwidth(), self._px(480)), cap_w)
        cur_h = self.root.winfo_height()
        cap_h = max(self._px(540), int(self.root.winfo_screenheight() * 0.90))
        if req_h > cur_h:
            self.root.geometry(f"{cur_w}x{min(req_h, cap_h)}")

    def _build_ui(self) -> None:
        container = tk.Frame(self.root, bg=BG_ROOT, padx=self._px(20), pady=self._px(18))
        container.pack(fill="both", expand=True)

        # Header row: badge + title + status pill
        header = tk.Frame(container, bg=BG_ROOT)
        header.pack(fill="x", pady=(0, self._px(14)))

        badge = tk.Label(
            header,
            text="WD",
            bg=ACCENT_BLUE,
            fg=FG_TEXT,
            font=("Segoe UI", 11, "bold"),
            padx=self._px(9),
            pady=self._px(4),
        )
        badge.pack(side="left")

        title_block = tk.Frame(header, bg=BG_ROOT)
        title_block.pack(side="left", padx=(self._px(10), 0))
        tk.Label(
            title_block,
            text="WebDesk Host",
            bg=BG_ROOT,
            fg=FG_TEXT,
            font=("Segoe UI", 14, "bold"),
        ).pack(anchor="w")
        self._status_detail_var = tk.StringVar(value=self.config.server_url)
        tk.Label(
            title_block,
            textvariable=self._status_detail_var,
            bg=BG_ROOT,
            fg=FG_MUTED,
            font=("Segoe UI", 8),
        ).pack(anchor="w")

        self._status_pill = tk.Label(
            header,
            text="Connecting...",
            bg=STATUS_AMBER,
            fg="#0b1220",
            font=("Segoe UI", 9, "bold"),
            padx=self._px(10),
            pady=self._px(4),
        )
        self._status_pill.pack(side="right")

        # Desk ID card
        id_card = self._make_card(container)
        id_card.pack(fill="x", pady=(0, self._px(12)))

        tk.Label(
            id_card,
            text="YOUR DESK ID",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w")

        id_row = tk.Frame(id_card, bg=BG_CARD)
        id_row.pack(fill="x", pady=(self._px(6), 0))

        self._desk_id_var = tk.StringVar(value=self.config.formatted_desk_id)
        tk.Label(
            id_row,
            textvariable=self._desk_id_var,
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Consolas", 24, "bold"),
        ).pack(side="left")

        self._copy_btn = tk.Button(
            id_row,
            text="Copy ID",
            command=self._copy_desk_id,
            bg=BTN_SECONDARY,
            fg=FG_TEXT,
            activebackground=BTN_SECONDARY_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=self._px(12),
            pady=self._px(6),
            cursor="hand2",
        )
        self._copy_btn.pack(side="right")

        alias_row = tk.Frame(id_card, bg=BG_CARD)
        alias_row.pack(fill="x", pady=(self._px(8), 0))

        tk.Label(
            alias_row,
            text="Alias:",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8, "bold"),
        ).pack(side="left", padx=(0, self._px(6)))

        self._save_alias_btn = tk.Button(
            alias_row,
            text="Save Name",
            command=self._on_save_alias,
            bg=BTN_SECONDARY,
            fg=FG_TEXT,
            activebackground=BTN_SECONDARY_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=self._px(10),
            pady=self._px(4),
            cursor="hand2",
        )
        self._save_alias_btn.pack(side="right")

        self._alias_var = tk.StringVar(value=self.config.effective_hostname)
        self._alias_entry = tk.Entry(
            alias_row,
            textvariable=self._alias_var,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9),
            highlightthickness=1,
            highlightbackground=BORDER_SUBTLE,
            highlightcolor=ACCENT_BLUE,
        )
        self._alias_entry.pack(
            side="left",
            fill="x",
            expand=True,
            ipady=self._px(4),
            padx=(0, self._px(6)),
        )
        self._alias_entry.bind("<Return>", lambda _e: self._on_save_alias())

        # Web Viewer Access card (Embedded Server LAN URL + 1-click browser launch)
        web_card = self._make_card(container)
        web_card.pack(fill="x", pady=(0, self._px(12)))

        web_header = tk.Frame(web_card, bg=BG_CARD)
        web_header.pack(fill="x")

        tk.Label(
            web_header,
            text="WEB VIEWER ACCESS",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8, "bold"),
        ).pack(side="left")

        self._embedded_status_var = tk.StringVar(value="Starting...")
        self._embedded_status_label = tk.Label(
            web_header,
            textvariable=self._embedded_status_var,
            bg=BG_CARD,
            fg=STATUS_AMBER,
            font=("Segoe UI", 8, "bold"),
        )
        self._embedded_status_label.pack(side="right")

        web_row = tk.Frame(web_card, bg=BG_CARD)
        web_row.pack(fill="x", pady=(self._px(6), self._px(4)))

        self._web_url_var = tk.StringVar(value=self._embedded_server.lan_url)
        tk.Label(
            web_row,
            textvariable=self._web_url_var,
            bg=BG_CARD,
            fg=ACCENT_BLUE,
            font=("Consolas", 10, "bold"),
        ).pack(side="left")

        tk.Button(
            web_row,
            text="Open Browser",
            command=self._open_browser,
            bg=ACCENT_BLUE,
            fg=FG_TEXT,
            activebackground=ACCENT_BLUE_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=self._px(10),
            pady=self._px(4),
            cursor="hand2",
        ).pack(side="right")

        self._copy_link_btn = tk.Button(
            web_row,
            text="Copy Link",
            command=self._copy_web_link,
            bg=BTN_SECONDARY,
            fg=FG_TEXT,
            activebackground=BTN_SECONDARY_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=self._px(10),
            pady=self._px(4),
            cursor="hand2",
        )
        self._copy_link_btn.pack(side="right", padx=(0, self._px(6)))

        self._embedded_enabled_var = tk.BooleanVar(value=self._run_embedded_server)
        self._embedded_check = tk.Checkbutton(
            web_card,
            text=f"Run built-in local server (Port {self._embedded_server.port})",
            variable=self._embedded_enabled_var,
            command=self._on_toggle_embedded_server,
            bg=BG_CARD,
            fg=FG_TEXT,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        self._embedded_check.pack(anchor="w", pady=(self._px(2), 0))

        # Signaling server URL card
        server_card = self._make_card(container)
        server_card.pack(fill="x", pady=(0, self._px(12)))

        tk.Label(
            server_card,
            text="SIGNALING SERVER URL",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w")

        server_row = tk.Frame(server_card, bg=BG_CARD)
        server_row.pack(fill="x", pady=(self._px(6), 0))

        self._server_var = tk.StringVar(value=self.config.server_url)
        server_entry = tk.Entry(
            server_row,
            textvariable=self._server_var,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Consolas", 10),
            highlightthickness=1,
            highlightbackground=BORDER_SUBTLE,
            highlightcolor=ACCENT_BLUE,
        )
        server_entry.pack(
            side="left",
            fill="x",
            expand=True,
            ipady=self._px(6),
            padx=(0, self._px(8)),
        )

        tk.Button(
            server_row,
            text="Reconnect",
            command=self._on_reconnect_clicked,
            bg=ACCENT_BLUE,
            fg=FG_TEXT,
            activebackground=ACCENT_BLUE_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=self._px(12),
            pady=self._px(5),
            cursor="hand2",
        ).pack(side="right")

        # Unattended Access card
        pw_card = self._make_card(container)
        pw_card.pack(fill="x", pady=(0, self._px(12)))

        tk.Label(
            pw_card,
            text="UNATTENDED ACCESS",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w")

        self._allow_pw_var = tk.BooleanVar(value=self.config.password_enabled)
        tk.Checkbutton(
            pw_card,
            text="Allow password login",
            variable=self._allow_pw_var,
            command=self._on_toggle_password_login,
            bg=BG_CARD,
            fg=FG_TEXT,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            font=("Segoe UI", 10),
            cursor="hand2",
        ).pack(anchor="w", pady=(self._px(6), self._px(6)))

        pw_row = tk.Frame(pw_card, bg=BG_CARD)
        pw_row.pack(fill="x")

        self._pw_var = tk.StringVar(value="")
        pw_entry = tk.Entry(
            pw_row,
            textvariable=self._pw_var,
            show="*",
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 10),
            highlightthickness=1,
            highlightbackground=BORDER_SUBTLE,
            highlightcolor=ACCENT_BLUE,
        )
        pw_entry.pack(
            side="left",
            fill="x",
            expand=True,
            ipady=self._px(6),
            padx=(0, self._px(8)),
        )

        tk.Button(
            pw_row,
            text="Save Password",
            command=self._on_save_password,
            bg=BTN_SECONDARY,
            fg=FG_TEXT,
            activebackground=BTN_SECONDARY_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=self._px(12),
            pady=self._px(5),
            cursor="hand2",
        ).pack(side="right")

        initial_pw_hint = (
            "Password login is active (enter new password to replace)"
            if self.config.password_enabled
            else "No password configured (interactive approval required)"
        )
        self._pw_hint_var = tk.StringVar(value=initial_pw_hint)
        tk.Label(
            pw_card,
            textvariable=self._pw_hint_var,
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8),
        ).pack(anchor="w", pady=(self._px(6), 0))

        # System & File Transfer card
        sys_card = self._make_card(container)
        sys_card.pack(fill="x", pady=(0, self._px(12)))
        self._system_card = sys_card

        tk.Label(
            sys_card,
            text="SYSTEM & FILE TRANSFER",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w")

        priv_row = tk.Frame(sys_card, bg=BG_CARD)
        priv_row.pack(fill="x", pady=(self._px(6), self._px(4)))

        if self._is_admin:
            self._privilege_label = tk.Label(
                priv_row,
                text="Privilege: Administrator (Full UAC Control)",
                bg=BG_CARD,
                fg=STATUS_GREEN,
                font=("Segoe UI", 9, "bold"),
            )
            self._privilege_label.pack(side="left")
        else:
            self._run_admin_btn = tk.Button(
                priv_row,
                text="Run as Admin",
                command=self._on_run_as_admin_clicked,
                bg=BTN_SECONDARY,
                fg=FG_TEXT,
                activebackground=BTN_SECONDARY_HOVER,
                activeforeground=FG_TEXT,
                relief="flat",
                font=("Segoe UI", 8, "bold"),
                padx=self._px(10),
                pady=self._px(4),
                cursor="hand2",
            )
            self._run_admin_btn.pack(side="right")
            self._privilege_label = tk.Label(
                priv_row,
                text="Privilege: Standard User",
                bg=BG_CARD,
                fg=FG_TEXT,
                font=("Segoe UI", 9),
            )
            self._privilege_label.pack(side="left")

        self._autostart_var = tk.BooleanVar(value=is_autostart_enabled())
        self._autostart_check = tk.Checkbutton(
            sys_card,
            text="Start with Windows (minimized to tray)",
            variable=self._autostart_var,
            command=self._on_toggle_autostart_checkbox,
            bg=BG_CARD,
            fg=FG_TEXT,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        self._autostart_check.pack(anchor="w", pady=(self._px(2), self._px(2)))

        ft_row = tk.Frame(sys_card, bg=BG_CARD)
        ft_row.pack(fill="x", pady=(self._px(2), 0))

        self._open_transfers_btn = tk.Button(
            ft_row,
            text="Open Transfers",
            command=self._open_transfers_folder,
            bg=BTN_SECONDARY,
            fg=FG_TEXT,
            activebackground=BTN_SECONDARY_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=self._px(10),
            pady=self._px(4),
            cursor="hand2",
        )
        self._open_transfers_btn.pack(side="right")

        self._file_transfer_var = tk.BooleanVar(value=bool(self.config.file_transfer_enabled))
        self._file_transfer_check = tk.Checkbutton(
            ft_row,
            text="Allow remote file transfer",
            variable=self._file_transfer_var,
            command=self._on_toggle_file_transfer,
            bg=BG_CARD,
            fg=FG_TEXT,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        self._file_transfer_check.pack(side="left")

        # Inline Pending Request fallback banner (shown while consent is awaiting user action)
        self._pending_card = tk.Frame(
            container,
            bg=BG_CARD,
            padx=self._px(14),
            pady=self._px(12),
            highlightthickness=1,
            highlightbackground=STATUS_AMBER,
        )
        tk.Label(
            self._pending_card,
            text="INCOMING CONNECTION REQUEST",
            bg=BG_CARD,
            fg=STATUS_AMBER,
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w")

        self._pending_info_var = tk.StringVar(value="")
        tk.Label(
            self._pending_card,
            textvariable=self._pending_info_var,
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 10, "bold"),
            wraplength=self._px(390),
            justify="left",
        ).pack(anchor="w", pady=(self._px(4), self._px(8)))

        pending_btns = tk.Frame(self._pending_card, bg=BG_CARD)
        pending_btns.pack(fill="x")
        tk.Button(
            pending_btns,
            text="Accept",
            command=lambda: self._resolve_inline_pending(True),
            bg=STATUS_GREEN,
            fg="#0b1220",
            activebackground="#059669",
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=self._px(12),
            pady=self._px(6),
            cursor="hand2",
        ).pack(side="left", expand=True, fill="x", padx=(0, self._px(6)))
        tk.Button(
            pending_btns,
            text="Reject",
            command=lambda: self._resolve_inline_pending(False),
            bg=STATUS_RED,
            fg=FG_TEXT,
            activebackground=STATUS_RED_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=self._px(12),
            pady=self._px(6),
            cursor="hand2",
        ).pack(side="right", expand=True, fill="x", padx=(self._px(6), 0))

        # Active Session card (dynamically shown while one or more viewers are connected)
        self._session_card = tk.Frame(
            container,
            bg=BG_CARD,
            padx=self._px(14),
            pady=self._px(12),
            highlightthickness=1,
            highlightbackground=STATUS_GREEN,
        )
        self._session_title_var = tk.StringVar(value="ACTIVE SESSION")
        tk.Label(
            self._session_card,
            textvariable=self._session_title_var,
            bg=BG_CARD,
            fg=STATUS_GREEN,
            font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w")

        self._viewer_info_var = tk.StringVar(value="")
        self._session_rows_frame = tk.Frame(self._session_card, bg=BG_CARD)
        self._session_rows_frame.pack(fill="x", pady=(self._px(4), 0))

        self._disconnect_all_btn = tk.Button(
            self._session_card,
            text="Disconnect All Sessions",
            command=lambda: self._on_disconnect_session(None),
            bg=STATUS_RED,
            fg=FG_TEXT,
            activebackground=STATUS_RED_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            padx=self._px(14),
            pady=self._px(7),
            cursor="hand2",
        )

        # Footer row with preset metadata + Hide to Tray / Quit actions
        footer = tk.Frame(container, bg=BG_ROOT)
        footer.pack(side="bottom", fill="x", pady=(self._px(8), 0))

        tk.Label(
            footer,
            text=f"Quality: {self.quality.capitalize()}  |  Auto-Accept: {'On' if self.auto_accept else 'Off'}",
            bg=BG_ROOT,
            fg=FG_MUTED,
            font=("Segoe UI", 8),
        ).pack(side="left")

        tk.Button(
            footer,
            text="Quit",
            command=self._quit_app,
            bg=BTN_SECONDARY,
            fg=FG_TEXT,
            activebackground=STATUS_RED_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=self._px(10),
            pady=self._px(3),
            cursor="hand2",
        ).pack(side="right")

        if self.enable_tray:
            tk.Button(
                footer,
                text="Hide to Tray",
                command=self._hide_to_tray,
                bg=BTN_SECONDARY,
                fg=FG_TEXT,
                activebackground=BTN_SECONDARY_HOVER,
                activeforeground=FG_TEXT,
                relief="flat",
                font=("Segoe UI", 8, "bold"),
                padx=self._px(10),
                pady=self._px(3),
                cursor="hand2",
            ).pack(side="right", padx=(0, self._px(6)))

    def _make_card(self, parent: tk.Widget) -> tk.Frame:
        return tk.Frame(
            parent,
            bg=BG_CARD,
            padx=self._px(14),
            pady=self._px(12),
            highlightthickness=1,
            highlightbackground=BORDER_SUBTLE,
        )

    def _resolve_inline_pending(self, accepted: bool) -> None:
        resolve_fn = self._pending_resolve_fn
        if resolve_fn is not None:
            resolve_fn(accepted)

    def _hide_inline_pending_card(self) -> None:
        self._pending_resolve_fn = None
        self._pending_info_var.set("")
        if self._pending_card.winfo_manager():
            self._pending_card.pack_forget()

    def _sync_inline_pending_card(self) -> None:
        if not self._active_consent_dialogs:
            self._hide_inline_pending_card()
            return
        rem_sid = next(reversed(self._active_consent_dialogs))
        _rem_dlg, rem_resolve = self._active_consent_dialogs[rem_sid]
        rem_name, rem_ip = self._pending_requests_info.get(rem_sid, ("Viewer", "unknown"))
        self._pending_resolve_fn = rem_resolve
        extra = len(self._active_consent_dialogs) - 1
        if extra > 0:
            self._pending_info_var.set(f"{rem_name} ({rem_ip}) wants to connect (+{extra} more)")
        else:
            self._pending_info_var.set(f"{rem_name} ({rem_ip}) wants to connect")
        if not self._pending_card.winfo_manager():
            self._pending_card.pack(fill="x", pady=(0, self._px(12)))
            self._ensure_root_fits_content()

    def _copy_desk_id(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self.config.formatted_desk_id)
        self.root.update_idletasks()
        self._copy_btn.configure(text="Copied!", bg=STATUS_GREEN, fg="#0b1220")
        if self._copy_reset_after_id is not None:
            try:
                self.root.after_cancel(self._copy_reset_after_id)
            except Exception:
                pass
        self._copy_reset_after_id = self.root.after(
            1500,
            lambda: self._copy_btn.configure(text="Copy ID", bg=BTN_SECONDARY, fg=FG_TEXT),
        )

    def _on_save_alias(self) -> None:
        cleaned = _sanitize_alias(self._alias_var.get())
        self.config.device_alias = cleaned
        self._alias_var.set(self.config.effective_hostname)
        self.config.save()
        if self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self.agent.refresh_registration(), self._loop)
        self._save_alias_btn.configure(text="Saved!", bg=STATUS_GREEN, fg="#0b1220")
        if self._alias_reset_after_id is not None:
            try:
                self.root.after_cancel(self._alias_reset_after_id)
            except Exception:
                pass
        self._alias_reset_after_id = self.root.after(
            1500,
            lambda: self._save_alias_btn.configure(
                text="Save Name",
                bg=BTN_SECONDARY,
                fg=FG_TEXT,
            ),
        )

    def _get_display_viewer_url(self) -> str:
        if not is_local_signaling_url(self.config.server_url):
            return derive_viewer_url(self.config.server_url)
        return self._embedded_server.lan_url

    def _get_open_browser_url(self) -> str:
        if not is_local_signaling_url(self.config.server_url):
            return derive_viewer_url(self.config.server_url)
        return self._embedded_server.local_url

    def _copy_web_link(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self._get_display_viewer_url())
        self.root.update_idletasks()
        self._copy_link_btn.configure(text="Copied!", bg=STATUS_GREEN, fg="#0b1220")
        if self._copy_link_reset_after_id is not None:
            try:
                self.root.after_cancel(self._copy_link_reset_after_id)
            except Exception:
                pass
        self._copy_link_reset_after_id = self.root.after(
            1500,
            lambda: self._copy_link_btn.configure(text="Copy Link", bg=BTN_SECONDARY, fg=FG_TEXT),
        )

    def _open_browser(self) -> None:
        webbrowser.open(self._get_open_browser_url())

    def _get_autostart_state(self) -> bool:
        return is_autostart_enabled()

    def _open_transfers_folder(self) -> None:
        open_folder_in_explorer(default_transfers_dir())

    def _on_toggle_autostart_checkbox(self) -> None:
        desired = bool(self._autostart_var.get())
        ok = set_autostart_enabled(desired)
        if not ok:
            self._autostart_var.set(is_autostart_enabled())
        self._sync_tray_state()

    def _toggle_autostart_from_tray(self) -> None:
        target = not is_autostart_enabled()
        set_autostart_enabled(target)
        self._autostart_var.set(is_autostart_enabled())
        self._sync_tray_state()

    def _on_toggle_file_transfer(self) -> None:
        self.config.file_transfer_enabled = bool(self._file_transfer_var.get())
        self.config.save()
        if self._loop.is_running():
            try:
                self._loop.call_soon_threadsafe(self.agent.notify_file_transfer_changed)
            except RuntimeError:
                pass

    def _on_run_as_admin_clicked(self) -> None:
        if self._relaunching_admin or self._closing:
            return
        self._relaunching_admin = True
        if self._run_admin_btn is not None:
            self._run_admin_btn.configure(state="disabled", text="Elevating...")

        launch_args = [*self._relaunch_args, "--wait-for-mutex", "15"]

        def _worker() -> None:
            ok = relaunch_as_admin(launch_args)
            if ok:
                self._ui_queue.put(("quit", None))
            else:
                self._ui_queue.put(("admin_relaunch_cancelled", None))

        threading.Thread(target=_worker, name="webdesk-uac-relaunch", daemon=True).start()

    def _sync_after_embedded_start(self, ok: bool, mode: str, detail: str = "") -> None:
        """Sync config, GUI widgets, and tray after embedded server start/fallback."""
        if ok:
            host = (urlsplit(self.config.server_url).hostname or "").lower()
            changed = False
            if host in ("localhost", "127.0.0.1", "::1", ""):
                target_ws = self._embedded_server.ws_url
                if self.config.server_url != target_ws:
                    self.config.server_url = target_ws
                    changed = True
                self._server_var.set(target_ws)

            if (
                not self._cli_port_overridden
                and self._embedded_server.port != self.config.embedded_server_port
            ):
                self.config.embedded_server_port = self._embedded_server.port
                changed = True

            if changed and not self._cli_port_overridden:
                self.config.save()

        self._update_embedded_server_ui(ok, mode, detail)

    def _update_embedded_server_ui(self, ok: bool, mode: str, detail: str = "") -> None:
        self._web_url_var.set(self._get_display_viewer_url())
        self._embedded_check.configure(
            text=f"Run built-in local server (Port {self._embedded_server.port})"
        )
        if ok and mode == "embedded":
            self._embedded_status_var.set("Built-in Server: Running")
            self._embedded_status_label.configure(fg=STATUS_GREEN)
        elif (not is_local_signaling_url(self.config.server_url)) or (ok and mode == "external"):
            self._embedded_status_var.set("Internet / External Server")
            self._embedded_status_label.configure(fg=STATUS_GREEN)
        elif not ok:
            msg = f"Error: {detail}" if detail else "Server Error"
            self._embedded_status_var.set(msg[:42])
            self._embedded_status_label.configure(fg=STATUS_RED)
        else:
            self._embedded_status_var.set("Stopped")
            self._embedded_status_label.configure(fg=FG_MUTED)
        self._sync_tray_state()

    def _on_toggle_embedded_server(self) -> None:
        enabled = bool(self._embedded_enabled_var.get())
        self._run_embedded_server = enabled
        self.config.embedded_server_enabled = enabled
        self.config.save()

        if enabled:
            self._embedded_status_var.set("Starting...")
            self._embedded_status_label.configure(fg=STATUS_AMBER)

            def _start_worker() -> None:
                ok, info = self._embedded_server.start()
                self._ui_queue.put(
                    ("embedded_toggled_on", (ok, info if ok else "error", "" if ok else info))
                )

            threading.Thread(target=_start_worker, name="webdesk-server-toggle", daemon=True).start()
        else:
            self._embedded_server.stop()
            self._update_embedded_server_ui(True, "stopped")

    def _hide_to_tray(self) -> None:
        if not self.enable_tray or self._closing:
            self._quit_app()
            return
        self.root.withdraw()
        if not self._first_hide_notified and self._tray is not None:
            self._first_hide_notified = True
            self._tray.notify(
                "WebDesk Host",
                f"Running in system tray — ID: {self.config.formatted_desk_id}",
            )

    def _show_window(self) -> None:
        if self._closing:
            return
        self.root.deiconify()
        try:
            self.root.state("normal")
        except Exception:
            pass
        self._ensure_root_fits_content()
        self.root.lift()
        self.root.focus_force()

        # If a consent dialog is currently pending, bring it right to the front too
        for dialog, _resolve in list(self._active_consent_dialogs.values()):
            if dialog.winfo_exists():
                dialog.deiconify()
                dialog.attributes("-topmost", True)
                dialog.lift()
                dialog.focus_force()
                _bring_window_topmost_win32(dialog)

    def _on_reconnect_clicked(self) -> None:
        raw_url = self._server_var.get().strip()
        if not raw_url:
            return
        url = normalize_signaling_url(raw_url, default_port=self._embedded_server.port)
        self._server_var.set(url)
        self.config.server_url = url

        if not is_local_signaling_url(url):
            self._embedded_enabled_var.set(False)
            self._run_embedded_server = False
            self.config.embedded_server_enabled = False
            if self._embedded_server.is_running:
                def _stop_worker() -> None:
                    self._embedded_server.stop()
                    self._ui_queue.put(("embedded_status", (True, "external", "")))

                threading.Thread(target=_stop_worker, name="webdesk-server-stop", daemon=True).start()
            else:
                self._update_embedded_server_ui(True, "external")
        else:
            if self._embedded_server.is_running:
                self._update_embedded_server_ui(True, self._embedded_server.mode)
            else:
                self._update_embedded_server_ui(True, "stopped")

        self.config.save()
        if self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self.agent.reconnect(url), self._loop)

    def _on_toggle_password_login(self) -> None:
        if not self._allow_pw_var.get():
            self.config.clear_password()
            self.config.save()
            self._pw_var.set("")
            self._pw_hint_var.set("Password login disabled")
            if self._loop.is_running():
                asyncio.run_coroutine_threadsafe(self.agent.refresh_registration(), self._loop)
        else:
            if not self.config.password_hash:
                self._pw_hint_var.set("Enter a password below and click Save Password")

    def _on_save_password(self) -> None:
        plain = self._pw_var.get()
        if plain:
            self.config.set_password(plain)
            self.config.save()
            self._allow_pw_var.set(True)
            self._pw_var.set("")
            self._pw_hint_var.set("Password saved and active")
            if self._loop.is_running():
                asyncio.run_coroutine_threadsafe(self.agent.refresh_registration(), self._loop)
            return

        if not self._allow_pw_var.get():
            self.config.clear_password()
            self.config.save()
            self._pw_hint_var.set("Password login disabled")
            if self._loop.is_running():
                asyncio.run_coroutine_threadsafe(self.agent.refresh_registration(), self._loop)
        elif self.config.password_hash:
            self.config.password_enabled = True
            self.config.save()
            self._pw_hint_var.set("Existing password remains active")
            if self._loop.is_running():
                asyncio.run_coroutine_threadsafe(self.agent.refresh_registration(), self._loop)
        else:
            self._pw_hint_var.set("Enter a non-empty password first")

    def _on_disconnect_session(self, session_id: str | None = None) -> None:
        if self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self.agent.disconnect_session(reason="ended_by_host", session_id=session_id),
                self._loop,
            )

    # Callbacks executed on background asyncio thread -> pushed into thread-safe Queue
    def _handle_status_change(self, status: str, detail: str) -> None:
        self._ui_queue.put(("status", (status, detail)))

    def _handle_session_change(self, active: bool, viewer_info: dict[str, Any] | None) -> None:
        self._ui_queue.put(("session", (active, viewer_info)))

    async def _handle_consent_request(
        self,
        session_id: str,
        viewer_name: str,
        viewer_ip: str,
    ) -> bool:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self._ui_queue.put(("consent_request", (session_id, viewer_name, viewer_ip, loop, fut)))
        return await fut

    def _handle_consent_cancelled(self, session_id: str) -> None:
        self._ui_queue.put(("consent_cancelled", session_id))

    def _sync_tray_state(self) -> None:
        if self._tray is not None:
            self._tray.update_state(
                self._tray_status,
                self._tray_active_session,
                self._tray_detail,
                active_session_count=self._tray_active_session_count,
            )

    def _apply_status_update(self, status: str, detail: str) -> None:
        if status == "connected":
            self._status_pill.configure(text="Connected", bg=STATUS_GREEN, fg="#0b1220")
        elif status == "connecting":
            self._status_pill.configure(text="Connecting...", bg=STATUS_AMBER, fg="#0b1220")
        else:
            self._status_pill.configure(text="Disconnected", bg=STATUS_RED, fg=FG_TEXT)
        self._status_detail_var.set(detail or self.config.server_url)

        self._tray_status = status
        self._tray_detail = detail or self.config.server_url
        self._sync_tray_state()

    def _apply_session_update(self, active: bool, viewer_info: dict[str, Any] | None) -> None:
        sessions: list[dict[str, Any]] = []
        if active and viewer_info:
            raw_sessions = viewer_info.get("sessions")
            if isinstance(raw_sessions, list) and raw_sessions:
                sessions = [s for s in raw_sessions if isinstance(s, dict)]
            else:
                sessions = [viewer_info]

        for child in list(self._session_rows_frame.winfo_children()):
            child.destroy()

        if sessions:
            count = len(sessions)
            self._session_title_var.set(
                f"ACTIVE SESSIONS ({count})" if count >= 2 else "ACTIVE SESSION"
            )
            first = sessions[0]
            first_name = str(first.get("viewer_name") or "Viewer")
            first_ip = str(first.get("viewer_ip") or "unknown")
            if count == 1:
                self._viewer_info_var.set(f"Connected: {first_name} ({first_ip})")
            else:
                self._viewer_info_var.set(f"Connected: {count} devices")

            for idx, sess in enumerate(sessions):
                sid = sess.get("session_id")
                name = str(sess.get("viewer_name") or "Viewer")
                disp_name = name if len(name) <= 36 else f"{name[:33]}..."
                ip = str(sess.get("viewer_ip") or "unknown")
                row = tk.Frame(self._session_rows_frame, bg=BG_CARD)
                row.pack(fill="x", pady=(self._px(4) if idx > 0 else 0, self._px(4)))
                # Pack Disconnect button FIRST so long viewer names can never push it off-screen.
                tk.Button(
                    row,
                    text="Disconnect",
                    command=lambda s_id=sid: self._on_disconnect_session(s_id),
                    bg=STATUS_RED,
                    fg=FG_TEXT,
                    activebackground=STATUS_RED_HOVER,
                    activeforeground=FG_TEXT,
                    relief="flat",
                    font=("Segoe UI", 9, "bold"),
                    padx=self._px(10),
                    pady=self._px(4),
                    cursor="hand2",
                ).pack(side="right")
                tk.Label(
                    row,
                    text=f"{disp_name} ({ip})",
                    bg=BG_CARD,
                    fg=FG_TEXT,
                    font=("Segoe UI", 10, "bold"),
                    anchor="w",
                    justify="left",
                ).pack(side="left", fill="x", expand=True, padx=(0, self._px(8)))

            if count >= 2:
                if not self._disconnect_all_btn.winfo_manager():
                    self._disconnect_all_btn.pack(fill="x", pady=(self._px(8), 0))
            elif self._disconnect_all_btn.winfo_manager():
                self._disconnect_all_btn.pack_forget()

            if not self._session_card.winfo_manager():
                self._session_card.pack(fill="x", pady=(0, self._px(12)))
            self._ensure_root_fits_content()
            self._tray_active_session = True
            self._tray_active_session_count = count
        else:
            self._session_title_var.set("ACTIVE SESSION")
            self._viewer_info_var.set("")
            if self._disconnect_all_btn.winfo_manager():
                self._disconnect_all_btn.pack_forget()
            if self._session_card.winfo_manager():
                self._session_card.pack_forget()
            self._tray_active_session = False
            self._tray_active_session_count = 0

        self._sync_tray_state()

    def _show_consent_dialog(
        self,
        session_id: str,
        viewer_name: str,
        viewer_ip: str,
        loop: asyncio.AbstractEventLoop,
        fut: asyncio.Future[bool],
    ) -> None:
        if fut.done() or self._closing:
            return

        dialog = tk.Toplevel(self.root)
        dialog.withdraw()
        dialog.title("Incoming Connection")
        dialog.configure(bg=BG_CARD)
        dialog.resizable(False, False)

        state = {"remaining": int(round(self.consent_timeout)), "timer_id": None, "resolved": False}

        def resolve(accepted: bool) -> None:
            if state["resolved"]:
                return
            state["resolved"] = True
            if state["timer_id"] is not None:
                try:
                    dialog.after_cancel(state["timer_id"])
                except Exception:
                    pass
                state["timer_id"] = None
            self._active_consent_dialogs.pop(session_id, None)
            self._pending_requests_info.pop(session_id, None)
            self._sync_inline_pending_card()
            if dialog.winfo_exists():
                dialog.destroy()
            if not fut.done() and loop.is_running():
                try:
                    loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(accepted))
                except RuntimeError:
                    pass

        self._active_consent_dialogs[session_id] = (dialog, resolve)
        self._pending_requests_info[session_id] = (viewer_name, viewer_ip)
        dialog.protocol("WM_DELETE_WINDOW", lambda: resolve(False))
        dialog.bind("<Return>", lambda _e: resolve(True))
        dialog.bind("<Escape>", lambda _e: resolve(False))

        # Populate inline pending banner in main window as fallback when restoring from tray
        self._sync_inline_pending_card()

        body = tk.Frame(dialog, bg=BG_CARD, padx=self._px(18), pady=self._px(16))
        body.pack(fill="both", expand=True)

        # Pack button row FIRST at bottom so buttons can never be clipped on High-DPI screens
        btn_row = tk.Frame(body, bg=BG_CARD)
        btn_row.pack(side="bottom", fill="x", pady=(self._px(14), 0))

        tk.Button(
            btn_row,
            text="Accept",
            command=lambda: resolve(True),
            bg=STATUS_GREEN,
            fg="#0b1220",
            activebackground="#059669",
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            padx=self._px(16),
            pady=self._px(8),
            cursor="hand2",
        ).pack(side="left", expand=True, fill="x", padx=(0, self._px(6)))

        tk.Button(
            btn_row,
            text="Reject",
            command=lambda: resolve(False),
            bg=STATUS_RED,
            fg=FG_TEXT,
            activebackground=STATUS_RED_HOVER,
            activeforeground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            padx=self._px(16),
            pady=self._px(8),
            cursor="hand2",
        ).pack(side="right", expand=True, fill="x", padx=(self._px(6), 0))

        tk.Label(
            body,
            text="Incoming Connection Request",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 12, "bold"),
        ).pack(anchor="w")

        tk.Label(
            body,
            text=f"Incoming Connection from {viewer_name} ({viewer_ip})",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 10),
            wraplength=self._px(380),
            justify="left",
        ).pack(anchor="w", pady=(self._px(8), self._px(10)))

        countdown_var = tk.StringVar(value=f"Expires in {state['remaining']}s")
        tk.Label(
            body,
            textvariable=countdown_var,
            bg=BG_CARD,
            fg=STATUS_AMBER,
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w")

        dialog.update_idletasks()
        w = max(dialog.winfo_reqwidth() + self._px(16), self._px(400))
        h = max(dialog.winfo_reqheight() + self._px(12), self._px(210))

        is_visible = bool(self.root.winfo_viewable())
        self.root.update_idletasks()
        if len(self._active_consent_dialogs) == 1:
            self._consent_cascade_seq = 0
            offset = 0
        else:
            self._consent_cascade_seq += 1
            offset = (self._consent_cascade_seq % 5) * self._px(24)
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        if is_visible:
            dialog.transient(self.root)
            x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - w) // 2) + offset
            y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - h) // 2) + offset
        else:
            # Root window is hidden in system tray: never attach transient(self.root),
            # otherwise Windows suppresses the Toplevel dialog too.
            x = max(0, (sw - w) // 2) + offset
            y = max(0, (sh - h) // 2) + offset
        if offset > 0:
            x = max(0, min(x, max(0, sw - w)))
            y = max(0, min(y, max(0, sh - h)))

        dialog.geometry(f"{w}x{h}+{x}+{y}")
        dialog.minsize(w, h)
        dialog.deiconify()
        dialog.attributes("-topmost", True)
        dialog.lift()
        dialog.focus_force()
        try:
            dialog.bell()
        except Exception:
            pass
        dialog.update()
        if state["resolved"] or not dialog.winfo_exists():
            return
        _bring_window_topmost_win32(dialog)

        if state["resolved"] or not dialog.winfo_exists():
            return

        if not is_visible and self._tray is not None:
            self._tray.notify(
                "Incoming WebDesk Connection",
                f"{viewer_name} ({viewer_ip}) wants to connect",
            )

        def tick() -> None:
            if state["resolved"] or not dialog.winfo_exists():
                return
            state["remaining"] -= 1
            if state["remaining"] <= 0:
                resolve(False)
                return
            countdown_var.set(f"Expires in {state['remaining']}s")
            state["timer_id"] = dialog.after(1000, tick)

        state["timer_id"] = dialog.after(1000, tick)

    def _cancel_consent_dialog(self, session_id: str) -> None:
        entry = self._active_consent_dialogs.pop(session_id, None)
        self._pending_requests_info.pop(session_id, None)
        if entry is not None:
            _dialog, resolve = entry
            resolve(False)
        else:
            self._sync_inline_pending_card()

    def _poll_queue(self) -> None:
        if self._closing:
            return
        while True:
            try:
                event_type, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break

            if event_type == "status":
                self._apply_status_update(*payload)
            elif event_type == "session":
                self._apply_session_update(*payload)
            elif event_type == "consent_request":
                self._show_consent_dialog(*payload)
            elif event_type == "consent_cancelled":
                self._cancel_consent_dialog(payload)
            elif event_type == "embedded_status":
                self._update_embedded_server_ui(*payload)
            elif event_type == "embedded_started":
                self._sync_after_embedded_start(*payload)
            elif event_type == "embedded_toggled_on":
                ok, mode, detail = payload
                if ok:
                    target_ws = self._embedded_server.ws_url
                    self.config.server_url = target_ws
                    self._server_var.set(target_ws)
                    self.config.embedded_server_port = self._embedded_server.port
                    self.config.save()
                    self._update_embedded_server_ui(ok, mode, detail)
                    if self._loop.is_running():
                        asyncio.run_coroutine_threadsafe(
                            self.agent.reconnect(target_ws),
                            self._loop,
                        )
                else:
                    self._update_embedded_server_ui(ok, mode, detail)
            elif event_type == "show_window":
                self._show_window()
            elif event_type == "open_browser":
                self._open_browser()
            elif event_type == "copy_web_link":
                self._copy_web_link()
            elif event_type == "copy_id":
                self._copy_desk_id()
            elif event_type == "open_transfers":
                self._open_transfers_folder()
            elif event_type == "toggle_autostart":
                self._toggle_autostart_from_tray()
            elif event_type == "admin_relaunch_cancelled":
                self._relaunching_admin = False
                if self._run_admin_btn is not None and self._run_admin_btn.winfo_exists():
                    self._run_admin_btn.configure(state="normal", text="Run as Admin")
            elif event_type == "disconnect_session":
                self._on_disconnect_session(payload)
            elif event_type == "quit":
                self._quit_app()
                return

        if not self._closing:
            self.root.after(100, self._poll_queue)

    def _run_background_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._agent_task = self._loop.create_task(self.agent.run())
        try:
            self._loop.run_until_complete(self._agent_task)
        except asyncio.CancelledError:
            pass
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.close()

    def _quit_app(self) -> None:
        if self._closing:
            return
        self._closing = True

        for session_id in list(self._active_consent_dialogs):
            self._cancel_consent_dialog(session_id)

        if self._tray is not None:
            self._tray.stop()

        if self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self.agent.stop(), self._loop)
            try:
                fut.result(timeout=3.0)
            except Exception:
                pass
            if self._agent_task is not None:
                self._loop.call_soon_threadsafe(self._agent_task.cancel)

        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

        self._embedded_server.stop()
        if self.root.winfo_exists():
            self.root.destroy()
        self._window_icon_photo = None

    def _on_close(self) -> None:
        self._quit_app()

    def run(self) -> None:
        """Start embedded server (if enabled), tray icon, asyncio engine, and Tk mainloop."""
        if self._run_embedded_server:
            ok, info = self._embedded_server.start()
            self._sync_after_embedded_start(
                ok,
                info if ok else "error",
                "" if ok else info,
            )
        else:
            self._update_embedded_server_ui(True, "stopped")

        if self._tray is not None:
            self._tray.start()

        self._thread = threading.Thread(
            target=self._run_background_loop,
            name="webdesk-host-asyncio",
            daemon=True,
        )
        self._thread.start()

        if self.start_minimized:
            if self.enable_tray:
                self.root.withdraw()
            else:
                self.root.iconify()

        self.root.after(100, self._poll_queue)
        self.root.mainloop()
