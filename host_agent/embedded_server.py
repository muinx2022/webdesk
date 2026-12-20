"""Embedded FastAPI/Uvicorn signaling & web viewer server controller."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
import urllib.request
from dataclasses import replace

import uvicorn

from server.config import load_settings
from server.main import create_app

logger = logging.getLogger(__name__)

DEFAULT_PORT = 17890


def detect_lan_ip() -> str:
    """Detect the primary LAN IPv4 address without sending network traffic."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        return ip or "127.0.0.1"
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


def is_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    """Return True if a TCP listener is accepting connections at (host, port)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def is_webdesk_server(host: str, port: int, timeout: float = 0.5) -> bool:
    """Return True only if (host, port) responds as a WebDesk signaling server."""
    url = f"http://{host}:{port}/api/health"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
        return (
            isinstance(data, dict)
            and data.get("status") == "ok"
            and "hosts_online" in data
            and "active_sessions" in data
        )
    except Exception:
        return False


def _can_bind(host: str, port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def find_free_port(preferred_start: int = DEFAULT_PORT, max_tries: int = 50) -> int:
    """Find an unoccupied TCP port starting at preferred_start, falling back to ephemeral."""
    start = max(1, min(65535, int(preferred_start)))
    for offset in range(max_tries):
        candidate = start + offset
        if candidate > 65535:
            break
        if not is_port_open("127.0.0.1", candidate) and _can_bind("0.0.0.0", candidate):
            return candidate

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("0.0.0.0", 0))
        return int(sock.getsockname()[1])


class EmbeddedServerController:
    """Runs the WebDesk FastAPI signaling and Web Viewer server in a background thread."""

    def __init__(self, host: str = "0.0.0.0", port: int = DEFAULT_PORT) -> None:
        self._host = host
        self._port = int(port)
        self._lock = threading.Lock()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._reused_external = False
        self._lan_ip = detect_lan_ip()

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    @property
    def lan_ip(self) -> str:
        return self._lan_ip

    @property
    def local_url(self) -> str:
        return f"http://localhost:{self._port}"

    @property
    def lan_url(self) -> str:
        return f"http://{self._lan_ip}:{self._port}"

    @property
    def ws_url(self) -> str:
        return f"ws://localhost:{self._port}/ws"

    @property
    def mode(self) -> str:
        if self._reused_external:
            return "external"
        if self._server is not None and self._thread is not None and self._thread.is_alive():
            return "embedded"
        return "stopped"

    @property
    def is_running(self) -> bool:
        return self._reused_external or (
            self._server is not None
            and self._thread is not None
            and self._thread.is_alive()
        )

    def start(self, wait_ready_timeout: float = 6.0) -> tuple[bool, str]:
        """Start the embedded server, reusing WebDesk or auto-falling back on port conflicts."""
        with self._lock:
            self._lan_ip = detect_lan_ip()

            if self.is_running:
                return True, ("external" if self._reused_external else "embedded")

            if is_port_open("127.0.0.1", self._port):
                if is_webdesk_server("127.0.0.1", self._port):
                    logger.info(
                        "Port %s is already running WebDesk; reusing external signaling server",
                        self._port,
                    )
                    self._reused_external = True
                    return True, "external"

                old_port = self._port
                fallback_start = DEFAULT_PORT if old_port < DEFAULT_PORT else old_port + 1
                new_port = find_free_port(preferred_start=fallback_start)
                logger.warning(
                    "Port %s is occupied by a non-WebDesk service; switching to free port %s",
                    old_port,
                    new_port,
                )
                self._port = new_port
            elif not _can_bind(self._host, self._port):
                old_port = self._port
                fallback_start = DEFAULT_PORT if old_port < DEFAULT_PORT else old_port + 1
                new_port = find_free_port(preferred_start=fallback_start)
                logger.warning(
                    "Port %s is unavailable for binding; switching to free port %s",
                    old_port,
                    new_port,
                )
                self._port = new_port

            base_settings = load_settings()
            resolved_settings = replace(
                base_settings,
                host=self._host,
                port=self._port,
            )
            app = create_app(settings=resolved_settings)

            # log_config=None avoids uvicorn calling sys.stdout.isatty() in --windowed EXEs.
            uv_config = uvicorn.Config(
                app,
                host=self._host,
                port=self._port,
                log_config=None,
                access_log=False,
                loop="asyncio",
            )
            server = uvicorn.Server(uv_config)
            server.install_signal_handlers = lambda: None

            startup_errors: list[str] = []

            def _run_server() -> None:
                try:
                    server.run()
                except SystemExit as exc:
                    startup_errors.append(f"Server exited during startup (code {exc.code})")
                    logger.error("Embedded signaling server exited during startup: %s", exc)
                except BaseException as exc:
                    startup_errors.append(str(exc))
                    logger.exception("Embedded signaling server failed: %s", exc)

            thread = threading.Thread(
                target=_run_server,
                name="webdesk-embedded-server",
                daemon=True,
            )
            self._server = server
            self._thread = thread
            self._reused_external = False
            thread.start()

        # Wait outside the lock for HTTP health readiness
        deadline = time.monotonic() + wait_ready_timeout
        health_url = f"http://127.0.0.1:{self._port}/api/health"
        while time.monotonic() < deadline:
            if startup_errors or not thread.is_alive():
                err = startup_errors[0] if startup_errors else "Embedded server exited unexpectedly"
                self.stop(timeout=1.0)
                return False, err

            if getattr(server, "started", False):
                try:
                    with urllib.request.urlopen(health_url, timeout=0.4) as resp:
                        if resp.status == 200:
                            logger.info(
                                "Embedded server listening on %s (LAN: %s)",
                                self.local_url,
                                self.lan_url,
                            )
                            return True, "embedded"
                except Exception:
                    pass

            time.sleep(0.05)

        self.stop(timeout=1.5)
        return False, f"Timed out waiting for embedded server on port {self._port}"

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the embedded server thread cleanly (idempotent)."""
        with self._lock:
            self._reused_external = False
            server = self._server
            thread = self._thread

        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive():
            first_wait = min(2.0, max(0.2, float(timeout) * 0.5))
            thread.join(timeout=first_wait)
            if thread.is_alive() and server is not None:
                server.force_exit = True
                second_wait = max(0.2, float(timeout) - first_wait)
                thread.join(timeout=second_wait)

        with self._lock:
            if thread is None or not thread.is_alive():
                if self._thread is thread:
                    self._thread = None
                if self._server is server:
                    self._server = None
