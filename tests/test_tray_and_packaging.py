"""Unit tests for system tray, embedded server, single-instance mutex, CLI, and logging."""

from __future__ import annotations

import asyncio
import gc
import ipaddress
import json
import logging
import socket
import sys
import threading
import tkinter as tk
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from PIL import Image

from host_agent.config import HostConfig
from host_agent.embedded_server import (
    EmbeddedServerController,
    detect_lan_ip,
    is_webdesk_server,
)
from host_agent.gui import WebDeskHostGUI
from host_agent.input_win32 import enable_dpi_awareness
from host_agent.main import build_parser, build_relaunch_args, configure_logging
from host_agent.single_instance import SingleInstanceGuard
from host_agent.tray import HostTrayController, create_tray_image, generate_ico_file


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestTrayIcons:
    def test_create_tray_image_states_and_dimensions(self) -> None:
        img_connected = create_tray_image(status="connected", active_session=False, size=64)
        img_connecting = create_tray_image(status="connecting", active_session=False, size=64)
        img_disconnected = create_tray_image(status="disconnected", active_session=False, size=64)
        img_active = create_tray_image(status="connected", active_session=True, size=64)

        images = [img_connected, img_connecting, img_disconnected, img_active]
        for img in images:
            assert isinstance(img, Image.Image)
            assert img.mode == "RGBA"
            assert img.size == (64, 64)

        byte_blobs = {img.tobytes() for img in images}
        assert len(byte_blobs) == 4

    def test_generate_ico_file_creates_valid_ico(self, tmp_path: Path) -> None:
        ico_path = tmp_path / "assets" / "webdesk.ico"
        result = generate_ico_file(ico_path)
        assert result == ico_path
        assert ico_path.is_file()
        assert ico_path.stat().st_size > 0

        with Image.open(ico_path) as loaded:
            assert loaded.format == "ICO"
            assert loaded.size[0] >= 16 and loaded.size[1] >= 16


class TestSingleInstanceGuard:
    def test_mutex_acquire_conflict_and_release(self) -> None:
        mutex_name = f"Local\\WebDeskTestMutex_{uuid.uuid4().hex}"
        guard1 = SingleInstanceGuard(mutex_name=mutex_name)
        guard2 = SingleInstanceGuard(mutex_name=mutex_name)

        try:
            assert guard1.acquire() is True
            assert guard1.acquired is True
            assert guard2.acquire() is False
            assert guard2.acquired is False

            guard1.release()
            assert guard1.acquired is False
            assert guard2.acquire() is True
            assert guard2.acquired is True
        finally:
            guard1.release()
            guard2.release()


class TestEmbeddedServerAndConfig:
    def test_detect_lan_ip_returns_valid_ipv4(self) -> None:
        ip = detect_lan_ip()
        parsed = ipaddress.IPv4Address(ip)
        assert parsed.version == 4

    def test_embedded_server_lifecycle_and_http_endpoints(self) -> None:
        port = _find_free_port()
        controller = EmbeddedServerController(host="127.0.0.1", port=port)

        try:
            ok, mode = controller.start(wait_ready_timeout=6.0)
            assert ok is True
            assert mode == "embedded"
            assert controller.is_running is True
            assert controller.ws_url == f"ws://localhost:{port}/ws"

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2.0) as resp:
                assert resp.status == 200
                health = json.loads(resp.read().decode("utf-8"))
                assert health["status"] == "ok"

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2.0) as resp:
                assert resp.status == 200
                html = resp.read().decode("utf-8")
                assert "WebDesk" in html
        finally:
            controller.stop()

        assert controller.is_running is False
        assert controller.mode == "stopped"

    def test_host_config_persists_embedded_server_fields(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "host_config.json"
        cfg1 = HostConfig.load(cfg_path)
        assert cfg1.embedded_server_enabled is True
        assert cfg1.embedded_server_port == 17890
        assert cfg1.file_transfer_enabled is True

        cfg1.embedded_server_enabled = False
        cfg1.embedded_server_port = 9123
        cfg1.file_transfer_enabled = False
        cfg1.save()

        cfg2 = HostConfig.load(cfg_path)
        assert cfg2.embedded_server_enabled is False
        assert cfg2.embedded_server_port == 9123
        assert cfg2.file_transfer_enabled is False

    def test_non_webdesk_service_triggers_auto_port_fallback(self) -> None:
        class _UnrelatedAppHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status": "ok", "service": "other-app"}')

            def log_message(self, format: str, *args) -> None:
                pass

        dummy_srv = HTTPServer(("127.0.0.1", 0), _UnrelatedAppHandler)
        occupied_port = int(dummy_srv.server_address[1])
        dummy_thread = threading.Thread(target=dummy_srv.serve_forever, daemon=True)
        dummy_thread.start()

        controller = EmbeddedServerController(host="127.0.0.1", port=occupied_port)
        try:
            assert is_webdesk_server("127.0.0.1", occupied_port) is False

            ok, mode = controller.start(wait_ready_timeout=6.0)
            assert ok is True
            assert mode == "embedded"
            assert controller.port != occupied_port
            assert is_webdesk_server("127.0.0.1", controller.port) is True

            # Starting a second controller on controller.port detects WebDesk and reuses it
            reuse_controller = EmbeddedServerController(host="127.0.0.1", port=controller.port)
            ok2, mode2 = reuse_controller.start(wait_ready_timeout=2.0)
            assert ok2 is True
            assert mode2 == "external"
            reuse_controller.stop()
        finally:
            controller.stop()
            dummy_srv.shutdown()
            dummy_srv.server_close()


class TestCLIAndWindowedLogging:
    def test_build_parser_tray_server_and_instance_flags(self) -> None:
        parser = build_parser()

        defaults = parser.parse_args([])
        assert defaults.start_minimized is False
        assert defaults.no_tray is False
        assert defaults.allow_multiple is False
        assert defaults.no_server is False
        assert defaults.port is None
        assert defaults.wait_for_mutex == 0.0

        parsed = parser.parse_args(
            [
                "--start-minimized",
                "--no-tray",
                "--allow-multiple",
                "--no-server",
                "--port",
                "9000",
                "--wait-for-mutex",
                "10",
            ]
        )
        assert parsed.start_minimized is True
        assert parsed.no_tray is True
        assert parsed.allow_multiple is True
        assert parsed.no_server is True
        assert parsed.port == 9000
        assert parsed.wait_for_mutex == 10.0

    def test_build_relaunch_args_preserves_flags_and_omits_password(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "--config",
                "C:\\custom\\host_config.json",
                "--server",
                "ws://127.0.0.1:18000/ws",
                "--quality",
                "ultra",
                "--auto-accept",
                "--no-tray",
                "--allow-multiple",
                "--no-server",
                "--port",
                "18000",
                "--password",
                "SuperSecretPassword!",
                "--wait-for-mutex",
                "12",
            ]
        )
        relaunch_args = build_relaunch_args(args)
        assert "--config" in relaunch_args and "C:\\custom\\host_config.json" in relaunch_args
        assert "--server" in relaunch_args and "ws://127.0.0.1:18000/ws" in relaunch_args
        assert "--quality" in relaunch_args and "ultra" in relaunch_args
        assert "--auto-accept" in relaunch_args
        assert "--no-tray" in relaunch_args
        assert "--allow-multiple" in relaunch_args
        assert "--no-server" in relaunch_args
        assert "--port" in relaunch_args and "18000" in relaunch_args
        assert "--password" not in relaunch_args
        assert "SuperSecretPassword!" not in relaunch_args
        assert "--wait-for-mutex" not in relaunch_args

    def test_configure_logging_with_none_stderr(
        self,
        tmp_path: Path,
        monkeypatch,
    ) -> None:
        monkeypatch.setattr(sys, "stderr", None)
        log_file = tmp_path / "logs" / "test.log"

        root_logger = logging.getLogger()
        original_handlers = list(root_logger.handlers)
        original_level = root_logger.level

        try:
            configured = configure_logging(log_file)
            assert configured == log_file
            logging.getLogger("host_agent.test").info("Windowed log entry ok")

            for handler in list(root_logger.handlers):
                handler.flush()

            assert log_file.is_file()
            assert "Windowed log entry ok" in log_file.read_text(encoding="utf-8")
        finally:
            for handler in list(root_logger.handlers):
                root_logger.removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass
            for handler in original_handlers:
                root_logger.addHandler(handler)
            root_logger.setLevel(original_level)


def _collect_buttons(widget: tk.Widget) -> list[tk.Button]:
    found: list[tk.Button] = []
    for child in widget.winfo_children():
        if isinstance(child, tk.Button):
            found.append(child)
        found.extend(_collect_buttons(child))
    return found


class TestHighDPIGeometry:
    def test_consent_dialog_buttons_fully_visible_under_high_dpi(self, tmp_path: Path) -> None:
        enable_dpi_awareness()
        cfg = HostConfig.load(tmp_path / "host_config.json")
        gui = WebDeskHostGUI(
            cfg,
            enable_tray=False,
            start_minimized=True,
            run_embedded_server=False,
        )
        gui.root.withdraw()

        loop = asyncio.new_event_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        try:
            gui._show_consent_dialog(
                "sess-dpi-test",
                "VeryLongViewerBrowserName-Chrome-Windows-11-Desktop",
                "192.168.100.242",
                loop,
                fut,
            )
            dialog, _resolve = gui._active_consent_dialogs["sess-dpi-test"]
            dialog.update()

            assert dialog.winfo_height() >= dialog.winfo_reqheight()
            buttons = {btn.cget("text"): btn for btn in _collect_buttons(dialog)}
            assert "Accept" in buttons and "Reject" in buttons

            dlg_bottom = dialog.winfo_rooty() + dialog.winfo_height()
            dlg_right = dialog.winfo_rootx() + dialog.winfo_width()
            for label in ("Accept", "Reject"):
                btn = buttons[label]
                assert bool(btn.winfo_ismapped()) is True
                assert btn.winfo_width() > 0 and btn.winfo_height() > 0
                assert btn.winfo_rooty() + btn.winfo_height() <= dlg_bottom
                assert btn.winfo_rootx() + btn.winfo_width() <= dlg_right
            assert gui._pending_card.winfo_manager() == "pack"
            gui._show_window()
            gui.root.update()
            assert bool(gui._pending_card.winfo_ismapped()) is True
            assert gui.root.winfo_height() >= gui.root.winfo_reqheight()
        finally:
            gui._quit_app()
            if not gui._loop.is_closed():
                gui._loop.close()
            if not loop.is_closed():
                loop.close()
            buttons = None
            dialog = None
            _resolve = None
            fut = None
            gui = None
            gc.collect()

    def test_multi_session_gui_rows_and_tray_labels(self, tmp_path: Path) -> None:
        cfg = HostConfig.load(tmp_path / "host_config.json")
        gui = WebDeskHostGUI(
            cfg,
            enable_tray=False,
            start_minimized=True,
            run_embedded_server=False,
        )
        tray = HostTrayController(
            desk_id_getter=lambda: "123 456 789",
            on_open=lambda: None,
            on_copy_id=lambda: None,
            on_disconnect_session=lambda: None,
            on_quit=lambda: None,
        )
        gui._tray = tray
        gui.root.withdraw()

        try:
            two_sessions = [
                {"session_id": "s1", "viewer_name": "DesktopPC", "viewer_ip": "10.0.0.1"},
                {"session_id": "s2", "viewer_name": "Phone", "viewer_ip": "10.0.0.2"},
            ]
            gui._apply_session_update(
                True,
                {**two_sessions[0], "count": 2, "sessions": two_sessions},
            )
            assert gui._session_title_var.get() == "ACTIVE SESSIONS (2)"
            assert len(gui._session_rows_frame.winfo_children()) == 2
            assert gui._disconnect_all_btn.winfo_manager() == "pack"
            row_buttons = [b.cget("text") for b in _collect_buttons(gui._session_rows_frame)]
            assert row_buttons == ["Disconnect", "Disconnect"]
            assert "2 Active Sessions" in tray._build_title()

            gui._apply_session_update(
                True,
                {**two_sessions[0], "count": 1, "sessions": [two_sessions[0]]},
            )
            assert gui._session_title_var.get() == "ACTIVE SESSION"
            assert len(gui._session_rows_frame.winfo_children()) == 1
            assert gui._disconnect_all_btn.winfo_manager() == ""
            assert "Active Session" in tray._build_title()
            assert "2 Active Sessions" not in tray._build_title()

            gui._apply_session_update(False, None)
            assert gui._session_card.winfo_manager() == ""
            assert tray._active_session_count == 0
        finally:
            gui._tray = None
            gui._quit_app()
            if not gui._loop.is_closed():
                gui._loop.close()
            gui = None
            gc.collect()

    def test_long_viewer_name_keeps_disconnect_button_visible_and_clamps_width(
        self,
        tmp_path: Path,
    ) -> None:
        enable_dpi_awareness()
        cfg = HostConfig.load(tmp_path / "host_config.json")
        gui = WebDeskHostGUI(
            cfg,
            enable_tray=False,
            start_minimized=True,
            run_embedded_server=False,
        )
        gui.root.withdraw()

        try:
            long_name = "VeryLongRemoteDeviceName-" + ("X" * 103)
            assert len(long_name) == 128
            gui._apply_session_update(
                True,
                {
                    "session_id": "s-long",
                    "viewer_name": long_name,
                    "viewer_ip": "192.168.100.242",
                    "count": 1,
                    "sessions": [
                        {
                            "session_id": "s-long",
                            "viewer_name": long_name,
                            "viewer_ip": "192.168.100.242",
                        }
                    ],
                },
            )
            gui._show_window()
            gui.root.update()

            rows = gui._session_rows_frame.winfo_children()
            assert len(rows) == 1
            buttons = _collect_buttons(rows[0])
            assert len(buttons) == 1
            btn = buttons[0]
            assert btn.cget("text") == "Disconnect"
            assert bool(btn.winfo_ismapped()) is True
            assert btn.winfo_width() > 0 and btn.winfo_height() > 0
            assert btn.winfo_rootx() + btn.winfo_width() <= (
                gui.root.winfo_rootx() + gui.root.winfo_width()
            )
            assert gui.root.winfo_width() <= gui.root.winfo_screenwidth()

            labels = [w for w in rows[0].winfo_children() if isinstance(w, tk.Label)]
            assert len(labels) == 1
            assert "..." in str(labels[0].cget("text"))
        finally:
            gui._quit_app()
            if not gui._loop.is_closed():
                gui._loop.close()
            gui = None
            gc.collect()

    def test_system_and_file_transfer_card_and_tray_callbacks(self, tmp_path: Path) -> None:
        enable_dpi_awareness()
        cfg_path = tmp_path / "host_config.json"
        cfg = HostConfig.load(cfg_path)
        gui = WebDeskHostGUI(
            cfg,
            enable_tray=False,
            start_minimized=True,
            run_embedded_server=False,
        )
        gui.root.withdraw()
        tray_events: list[str] = []
        tray = HostTrayController(
            desk_id_getter=lambda: "123 456 789",
            on_open=lambda: None,
            on_copy_id=lambda: None,
            on_disconnect_session=lambda: None,
            on_quit=lambda: None,
            autostart_getter=lambda: True,
            on_toggle_autostart=lambda: tray_events.append("toggle_autostart"),
            on_open_transfers=lambda: tray_events.append("open_transfers"),
        )
        tray._handle_toggle_autostart()
        tray._handle_open_transfers()
        assert tray_events == ["toggle_autostart", "open_transfers"]

        try:
            gui._show_window()
            gui.root.update()
            assert gui._system_card.winfo_manager() == "pack"
            assert bool(gui._system_card.winfo_ismapped()) is True
            buttons = {b.cget("text"): b for b in _collect_buttons(gui._system_card)}
            assert "Open Transfers" in buttons
            assert bool(buttons["Open Transfers"].winfo_ismapped()) is True

            assert gui._file_transfer_var.get() is True
            gui._file_transfer_var.set(False)
            gui._on_toggle_file_transfer()
            reloaded = HostConfig.load(cfg_path)
            assert reloaded.file_transfer_enabled is False
        finally:
            gui._quit_app()
            if not gui._loop.is_closed():
                gui._loop.close()
            gui = None
            gc.collect()

    def test_vps_server_url_normalization_switches_viewer_url_and_stops_embedded(
        self,
        tmp_path: Path,
    ) -> None:
        enable_dpi_awareness()
        cfg_path = tmp_path / "host_config.json"
        cfg = HostConfig.load(cfg_path)
        gui = WebDeskHostGUI(
            cfg,
            enable_tray=True,
            start_minimized=True,
            run_embedded_server=True,
        )
        gui.root.withdraw()

        try:
            gui._server_var.set("https://desk.tenmien.com")
            gui._on_reconnect_clicked()
            gui.root.update_idletasks()

            assert gui._server_var.get() == "wss://desk.tenmien.com/ws"
            assert gui.config.server_url == "wss://desk.tenmien.com/ws"
            assert gui._web_url_var.get() == "https://desk.tenmien.com"
            assert gui._embedded_status_var.get() == "Internet / External Server"
            assert gui._embedded_enabled_var.get() is False
            assert gui._run_embedded_server is False
            assert gui.config.embedded_server_enabled is False
            assert gui._tray is not None
            assert gui._tray._get_web_url() == "https://desk.tenmien.com"

            reloaded = HostConfig.load(cfg_path)
            assert reloaded.server_url == "wss://desk.tenmien.com/ws"
            assert reloaded.embedded_server_enabled is False
        finally:
            gui._quit_app()
            if not gui._loop.is_closed():
                gui._loop.close()
            gui = None
            gc.collect()

    def test_device_alias_gui_save_and_high_dpi_layout(self, tmp_path: Path) -> None:
        enable_dpi_awareness()
        cfg_path = tmp_path / "host_config.json"
        cfg = HostConfig.load(cfg_path)
        gui = WebDeskHostGUI(
            cfg,
            enable_tray=False,
            start_minimized=True,
            run_embedded_server=False,
        )
        gui.root.withdraw()

        try:
            gui._show_window()
            gui.root.update()
            assert bool(gui._alias_entry.winfo_ismapped()) is True
            assert bool(gui._save_alias_btn.winfo_ismapped()) is True
            assert gui.root.winfo_height() >= gui.root.winfo_reqheight()
            assert gui._save_alias_btn.winfo_rootx() + gui._save_alias_btn.winfo_width() <= (
                gui.root.winfo_rootx() + gui.root.winfo_width()
            )

            gui._alias_var.set("  nuc   onyx  ")
            gui._on_save_alias()
            assert gui.config.device_alias == "nuc onyx"
            assert gui._alias_var.get() == "nuc onyx"
            assert gui._save_alias_btn.cget("text") == "Saved!"

            reloaded = HostConfig.load(cfg_path)
            assert reloaded.device_alias == "nuc onyx"
            assert reloaded.effective_hostname == "nuc onyx"
        finally:
            gui._quit_app()
            if not gui._loop.is_closed():
                gui._loop.close()
            gui = None
            gc.collect()
