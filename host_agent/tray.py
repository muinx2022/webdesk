"""System tray icon rendering, .ico generation, and pystray controller."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

logger = logging.getLogger(__name__)

_BG_DARK = (15, 23, 42, 255)        # #0f172a
_BG_CARD = (30, 41, 59, 255)        # #1e293b
_BORDER = (51, 65, 85, 255)         # #334155
_ACCENT_BLUE = (59, 130, 246, 255)  # #3b82f6
_WHITE = (248, 250, 252, 255)       # #f8fafc
_GREEN = (16, 185, 129, 255)        # #10b981
_CYAN = (6, 182, 212, 255)          # #06b6d4
_AMBER = (245, 158, 11, 255)        # #f59e0b
_RED = (239, 68, 68, 255)           # #ef4444


def create_tray_image(
    status: str = "disconnected",
    active_session: bool = False,
    size: int = 64,
) -> Image.Image:
    """Render an RGBA WebDesk tray/app icon with a connection status indicator."""
    if size <= 0:
        raise ValueError(f"size must be positive, got {size}")

    # Supersample 4x for crisp anti-aliased edges at small tray sizes.
    scale = 4
    canvas_size = size * scale
    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = int(round(canvas_size * 0.05))
    radius = int(round(canvas_size * 0.22))
    border_w = max(2, int(round(canvas_size * 0.035)))

    # Rounded dark slate badge background
    draw.rounded_rectangle(
        (pad, pad, canvas_size - pad, canvas_size - pad),
        radius=radius,
        fill=_BG_DARK,
        outline=_BORDER,
        width=border_w,
    )

    # Stylized monitor frame in accent blue
    mon_left = int(round(canvas_size * 0.17))
    mon_top = int(round(canvas_size * 0.19))
    mon_right = int(round(canvas_size * 0.83))
    mon_bottom = int(round(canvas_size * 0.69))
    mon_radius = max(4, int(round(canvas_size * 0.08)))
    mon_stroke = max(3, int(round(canvas_size * 0.055)))

    draw.rounded_rectangle(
        (mon_left, mon_top, mon_right, mon_bottom),
        radius=mon_radius,
        fill=_BG_CARD,
        outline=_ACCENT_BLUE,
        width=mon_stroke,
    )

    # Monitor stand neck & base
    cx = canvas_size * 0.5
    stand_top = mon_bottom
    stand_bottom = int(round(canvas_size * 0.78))
    stand_w = max(4, int(round(canvas_size * 0.08)))
    draw.line((cx, stand_top, cx, stand_bottom), fill=_ACCENT_BLUE, width=stand_w)
    base_half = canvas_size * 0.16
    draw.line(
        (cx - base_half, stand_bottom, cx + base_half, stand_bottom),
        fill=_ACCENT_BLUE,
        width=max(3, int(round(canvas_size * 0.05))),
    )

    # Crisp geometric 'W' inside the monitor screen
    w_pts = [
        (canvas_size * 0.29, canvas_size * 0.33),
        (canvas_size * 0.38, canvas_size * 0.56),
        (canvas_size * 0.50, canvas_size * 0.40),
        (canvas_size * 0.62, canvas_size * 0.56),
        (canvas_size * 0.71, canvas_size * 0.33),
    ]
    w_stroke = max(3, int(round(canvas_size * 0.058)))
    draw.line(w_pts, fill=_WHITE, width=w_stroke, joint="curve")

    # Bottom-right status indicator badge
    dot_r = canvas_size * 0.17
    dot_cx = canvas_size * 0.80
    dot_cy = canvas_size * 0.80
    cutout_r = dot_r + max(3, canvas_size * 0.04)

    draw.ellipse(
        (dot_cx - cutout_r, dot_cy - cutout_r, dot_cx + cutout_r, dot_cy + cutout_r),
        fill=_BG_DARK,
    )

    if active_session:
        # Bright cyan ring with emerald center when a viewer is actively connected
        draw.ellipse(
            (dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r),
            fill=_GREEN,
            outline=_CYAN,
            width=max(3, int(round(canvas_size * 0.045))),
        )
    else:
        norm = (status or "disconnected").strip().lower()
        if norm == "connected":
            dot_color = _GREEN
        elif norm == "connecting":
            dot_color = _AMBER
        else:
            dot_color = _RED
        draw.ellipse(
            (dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r),
            fill=dot_color,
        )

    resampling = getattr(Image, "Resampling", Image).LANCZOS
    return img.resize((size, size), resample=resampling)


def generate_ico_file(output_path: Path | str) -> Path:
    """Generate a multi-resolution Windows .ico file for WebDesk Host."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    base_img = create_tray_image(status="connected", active_session=False, size=256)
    ico_sizes = [(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    base_img.save(target, format="ICO", sizes=ico_sizes)
    return target


class HostTrayController:
    """Manages the Windows system tray icon and context menu via pystray."""

    def __init__(
        self,
        *,
        desk_id_getter: Callable[[], str],
        on_open: Callable[[], None],
        on_copy_id: Callable[[], None],
        on_disconnect_session: Callable[[], None],
        on_quit: Callable[[], None],
        web_url_getter: Callable[[], str] | None = None,
        on_open_browser: Callable[[], None] | None = None,
        on_copy_web_link: Callable[[], None] | None = None,
        autostart_getter: Callable[[], bool] | None = None,
        on_toggle_autostart: Callable[[], None] | None = None,
        on_open_transfers: Callable[[], None] | None = None,
    ) -> None:
        self._desk_id_getter = desk_id_getter
        self._on_open = on_open
        self._on_copy_id = on_copy_id
        self._on_disconnect_session = on_disconnect_session
        self._on_quit = on_quit
        self._web_url_getter = web_url_getter
        self._on_open_browser = on_open_browser
        self._on_copy_web_link = on_copy_web_link
        self._autostart_getter = autostart_getter
        self._on_toggle_autostart = on_toggle_autostart
        self._on_open_transfers = on_open_transfers

        self._status = "connecting"
        self._active_session = False
        self._active_session_count = 0
        self._detail = ""
        self._icon: Any | None = None

    def _build_title(self) -> str:
        desk_id = self._desk_id_getter()
        if self._active_session:
            count = self._active_session_count if self._active_session_count > 0 else 1
            state_label = f"{count} Active Sessions" if count >= 2 else "Active Session"
        elif self._status == "connected":
            state_label = "Connected"
        elif self._status == "connecting":
            state_label = "Connecting"
        else:
            state_label = "Disconnected"

        title = f"WebDesk Host ({desk_id}) - {state_label}"
        if self._detail and not self._active_session:
            title = f"{title}: {self._detail}"
        return title[:127]

    def _get_web_url(self) -> str:
        if self._web_url_getter is not None:
            return self._web_url_getter()
        return "http://localhost:17890"

    def _handle_open(self, _icon: Any = None, _item: Any = None) -> None:
        self._on_open()

    def _handle_open_browser(self, _icon: Any = None, _item: Any = None) -> None:
        if self._on_open_browser is not None:
            self._on_open_browser()

    def _handle_copy_web_link(self, _icon: Any = None, _item: Any = None) -> None:
        if self._on_copy_web_link is not None:
            self._on_copy_web_link()

    def _handle_open_transfers(self, _icon: Any = None, _item: Any = None) -> None:
        if self._on_open_transfers is not None:
            self._on_open_transfers()

    def _handle_toggle_autostart(self, _icon: Any = None, _item: Any = None) -> None:
        if self._on_toggle_autostart is not None:
            self._on_toggle_autostart()

    def _handle_copy_id(self, _icon: Any = None, _item: Any = None) -> None:
        self._on_copy_id()

    def _handle_disconnect(self, _icon: Any = None, _item: Any = None) -> None:
        self._on_disconnect_session()

    def _handle_quit(self, _icon: Any = None, _item: Any = None) -> None:
        self._on_quit()

    def start(self) -> None:
        """Start the tray icon in detached background mode."""
        if self._icon is not None:
            return

        import pystray

        menu_items: list[Any] = [
            pystray.MenuItem("Open WebDesk", self._handle_open, default=True),
            pystray.MenuItem(
                "Open Web Viewer (Browser)",
                self._handle_open_browser,
                enabled=lambda _item: self._on_open_browser is not None,
            ),
            pystray.MenuItem(
                lambda _item: f"Copy Web Link ({self._get_web_url()})",
                self._handle_copy_web_link,
                enabled=lambda _item: self._on_copy_web_link is not None,
            ),
        ]
        if self._on_open_transfers is not None:
            menu_items.append(
                pystray.MenuItem("Open Transfers Folder", self._handle_open_transfers)
            )
        menu_items.extend(
            [
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    lambda _item: f"Copy ID ({self._desk_id_getter()})",
                    self._handle_copy_id,
                ),
            ]
        )
        if self._on_toggle_autostart is not None:
            menu_items.append(
                pystray.MenuItem(
                    "Start with Windows",
                    self._handle_toggle_autostart,
                    checked=(
                        (lambda _item: bool(self._autostart_getter()))
                        if self._autostart_getter is not None
                        else None
                    ),
                )
            )
        menu_items.extend(
            [
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    lambda _item: (
                        f"Disconnect All Sessions ({self._active_session_count})"
                        if self._active_session_count >= 2
                        else "Disconnect Session"
                    ),
                    self._handle_disconnect,
                    enabled=lambda _item: self._active_session,
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit WebDesk", self._handle_quit),
            ]
        )
        menu = pystray.Menu(*menu_items)

        icon = pystray.Icon(
            "WebDeskHost",
            create_tray_image(self._status, self._active_session),
            title=self._build_title(),
            menu=menu,
        )
        self._icon = icon
        try:
            icon.run_detached()
        except Exception as exc:
            logger.warning("Failed to start system tray icon: %s", exc)
            self._icon = None

    def update_state(
        self,
        status: str,
        active_session: bool,
        detail: str = "",
        active_session_count: int | None = None,
    ) -> None:
        """Update tray icon image, tooltip title, and menu enabled states."""
        self._status = status
        self._active_session = active_session
        self._active_session_count = (
            (int(active_session_count) if active_session_count is not None else (1 if active_session else 0))
            if active_session
            else 0
        )
        self._detail = detail

        icon = self._icon
        if icon is None:
            return

        try:
            icon.icon = create_tray_image(status, active_session)
            icon.title = self._build_title()
            icon.update_menu()
        except Exception as exc:
            logger.debug("Failed to update tray icon state: %s", exc)

    def notify(self, title: str, message: str) -> None:
        """Show a non-blocking tray toast notification if supported."""
        icon = self._icon
        if icon is None:
            return
        try:
            icon.notify(message, title)
        except Exception as exc:
            logger.debug("Tray notification skipped: %s", exc)

    def stop(self) -> None:
        """Stop and remove the tray icon cleanly (idempotent)."""
        icon = self._icon
        self._icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception as exc:
                logger.debug("Error stopping tray icon: %s", exc)
