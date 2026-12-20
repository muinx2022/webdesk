"""CLI and GUI entrypoint for the WebDesk Windows Host Agent."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import os
import sys
from collections.abc import Sequence
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit

from .capture import QUALITY_PRESETS
from .config import DEFAULT_EMBEDDED_SERVER_PORT, HostConfig
from .embedded_server import EmbeddedServerController
from .input_win32 import enable_dpi_awareness
from .rtc_host import RTCHostAgent, is_local_signaling_url, normalize_signaling_url
from .single_instance import SingleInstanceGuard

logger = logging.getLogger("host_agent")


def default_log_path() -> Path:
    """Return the default rotating log file path for the current OS."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "WebDesk" / "host.log"
    return Path.home() / ".webdesk" / "host.log"


def configure_logging(log_path: Path | str | None = None) -> Path:
    """Configure rotating file logging (and stderr stream logging if available)."""
    target = Path(log_path) if log_path is not None else default_log_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    root_logger = logging.getLogger()
    for existing in list(root_logger.handlers):
        root_logger.removeHandler(existing)
        try:
            existing.close()
        except Exception:
            pass

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    handlers: list[logging.Handler] = []

    file_handler = RotatingFileHandler(
        target,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    handlers.append(file_handler)

    if sys.stderr is not None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        handlers.append(stream_handler)

    root_logger.setLevel(logging.INFO)
    for handler in handlers:
        root_logger.addHandler(handler)

    return target


def _is_local_server_url(url: str) -> bool:
    return is_local_signaling_url(url)


def _show_already_running_notice() -> None:
    msg = "WebDesk Host is already running in the system tray."
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(None, msg, "WebDesk Host", 0x00000040)
            return
        except Exception:
            pass
    logger.info(msg)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for the WebDesk Host Agent."""
    parser = argparse.ArgumentParser(
        prog="host_agent",
        description="WebDesk Windows Host Agent (Screen Capture + WebRTC + Win32 Input)",
    )
    parser.add_argument(
        "--server",
        type=str,
        default=None,
        help="Signaling server WebSocket URL (e.g. ws://localhost:17890/ws)",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="Path to persistent host_config.json",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run in console mode without launching the Tkinter GUI",
    )
    parser.add_argument(
        "--auto-accept",
        action="store_true",
        help="Automatically accept incoming viewer connection requests",
    )
    parser.add_argument(
        "--password",
        type=str,
        default=None,
        help="Set unattended access password (pass empty string '' to disable)",
    )
    parser.add_argument(
        "--quality",
        choices=tuple(QUALITY_PRESETS.keys()),
        default="high",
        help="Initial stream quality preset (default: high)",
    )
    parser.add_argument(
        "--start-minimized",
        action="store_true",
        help="Start hidden in the system tray",
    )
    parser.add_argument(
        "--no-tray",
        action="store_true",
        help="Disable the system tray icon",
    )
    parser.add_argument(
        "--allow-multiple",
        action="store_true",
        help="Bypass the single-instance check and allow multiple GUI instances",
    )
    parser.add_argument(
        "--no-server",
        action="store_true",
        help="Disable the built-in local signaling and web viewer server",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Port for the built-in local signaling and web viewer server (default: {DEFAULT_EMBEDDED_SERVER_PORT})",
    )
    parser.add_argument(
        "--wait-for-mutex",
        type=float,
        default=0.0,
        help="Seconds to wait for an exiting instance to release the single-instance mutex",
    )
    return parser


def build_relaunch_args(args: argparse.Namespace) -> list[str]:
    """Preserve effective CLI flags across elevated relaunch without leaking --password."""
    forwarded: list[str] = []
    if getattr(args, "config", None):
        forwarded.extend(["--config", str(args.config)])
    if getattr(args, "server", None):
        forwarded.extend(["--server", str(args.server)])
    if getattr(args, "quality", None):
        forwarded.extend(["--quality", str(args.quality)])
    if getattr(args, "auto_accept", False):
        forwarded.append("--auto-accept")
    if getattr(args, "no_tray", False):
        forwarded.append("--no-tray")
    if getattr(args, "allow_multiple", False):
        forwarded.append("--allow-multiple")
    if getattr(args, "no_server", False):
        forwarded.append("--no-server")
    if getattr(args, "port", None) is not None:
        forwarded.extend(["--port", str(args.port)])
    return forwarded


async def _headless_consent_prompt(session_id: str, viewer_name: str, viewer_ip: str) -> bool:
    """Prompt on stdin for incoming connection approval in headless mode."""
    prompt = f"\n[WebDesk] Incoming connection ({session_id}) from {viewer_name} ({viewer_ip}). Accept? [y/N]: "

    def _ask() -> bool:
        try:
            answer = input(prompt).strip().lower()
        except EOFError:
            return False
        return answer in ("y", "yes")

    return await asyncio.to_thread(_ask)


async def _run_headless(
    config: HostConfig,
    *,
    quality: str,
    auto_accept: bool,
    embedded_server: EmbeddedServerController | None = None,
) -> None:
    def on_status(status: str, detail: str) -> None:
        logger.info("Status: %s (%s)", status, detail)

    def on_session(active: bool, viewer_info: dict | None) -> None:
        if active and viewer_info:
            logger.info(
                "Session active: %s (%s)",
                viewer_info.get("viewer_name", "Viewer"),
                viewer_info.get("viewer_ip", "unknown"),
            )
        else:
            logger.info("Session ended")

    agent = RTCHostAgent(
        config,
        quality=quality,
        auto_accept=auto_accept,
        on_status_change=on_status,
        on_session_change=on_session,
        on_consent_request=None if auto_accept else _headless_consent_prompt,
    )

    print(f"WebDesk Host Desk ID: {config.formatted_desk_id}")
    print(f"Signaling Server:     {config.server_url}")
    if embedded_server is not None and embedded_server.is_running:
        print(f"Web Viewer (LAN):     {embedded_server.lan_url} ({embedded_server.mode})")
    print(f"Password Protection:  {'Enabled' if config.password_enabled else 'Disabled'}")
    print(f"Quality Preset:       {quality}")
    print(f"Auto-Accept:          {'Enabled' if auto_accept else 'Disabled'}")

    try:
        await agent.run()
    except asyncio.CancelledError:
        pass
    finally:
        await agent.stop()


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for WebDesk Host Agent."""
    configure_logging()
    enable_dpi_awareness()

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    config = HostConfig.load(args.config)

    port = args.port if args.port is not None else config.embedded_server_port
    if port < 1 or port > 65535:
        port = DEFAULT_EMBEDDED_SERVER_PORT

    run_embedded = (not args.no_server) and config.embedded_server_enabled
    if args.server is not None and args.server.strip():
        config.server_url = normalize_signaling_url(args.server.strip(), default_port=port)
        if not _is_local_server_url(config.server_url):
            run_embedded = False
    elif args.port is not None:
        config.server_url = f"ws://localhost:{port}/ws"

    if args.password is not None:
        if args.password == "":
            config.clear_password()
        else:
            config.set_password(args.password)
        config.save()

    embedded_server = EmbeddedServerController(port=port)

    if args.headless:
        if run_embedded and _is_local_server_url(config.server_url):
            ok, info = embedded_server.start()
            if ok:
                config.server_url = embedded_server.ws_url
                if args.port is None and embedded_server.port != config.embedded_server_port:
                    config.embedded_server_port = embedded_server.port
                    config.save()
            else:
                logger.warning("Embedded server failed to start: %s", info)
        try:
            asyncio.run(
                _run_headless(
                    config,
                    quality=args.quality,
                    auto_accept=args.auto_accept,
                    embedded_server=embedded_server,
                )
            )
        except KeyboardInterrupt:
            pass
        finally:
            embedded_server.stop()
        return 0

    guard: SingleInstanceGuard | None = None
    if not args.allow_multiple:
        guard = SingleInstanceGuard()
        if not guard.acquire(timeout=max(0.0, float(args.wait_for_mutex))):
            _show_already_running_notice()
            return 0

    try:
        from .gui import WebDeskHostGUI

        gui = WebDeskHostGUI(
            config,
            quality=args.quality,
            auto_accept=args.auto_accept,
            start_minimized=args.start_minimized,
            enable_tray=not args.no_tray,
            embedded_server=embedded_server,
            run_embedded_server=run_embedded,
            cli_port_overridden=args.port is not None,
            relaunch_args=build_relaunch_args(args),
        )
        gui.run()
        return 0
    finally:
        embedded_server.stop()
        if guard is not None:
            guard.release()


if __name__ == "__main__":
    sys.exit(main())
