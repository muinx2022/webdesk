"""FastAPI signaling server and static asset host for WebDesk."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import (
    DEFAULT_TRUSTED_PROXIES,
    Settings,
    build_ice_servers,
    fetch_cloudflare_turn_ice_servers,
    load_settings,
)
from .registry import Registry, RegistryError, normalize_desk_id

logger = logging.getLogger(__name__)


async def _send_safe(websocket: WebSocket, payload: dict[str, Any]) -> bool:
    """Send JSON over WebSocket without raising if the peer is already closed."""
    try:
        await websocket.send_json(payload)
        return True
    except Exception:
        return False


def _is_trusted_proxy(direct_host: str, trusted_proxies: Sequence[str]) -> bool:
    """Return True if direct_host matches an entry or CIDR in trusted_proxies."""
    if "*" in trusted_proxies or direct_host in trusted_proxies:
        return True
    try:
        addr = ipaddress.ip_address(direct_host)
    except ValueError:
        return False

    candidates = [addr]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        candidates.append(addr.ipv4_mapped)

    for entry in trusted_proxies:
        if entry in ("*", "testclient", "localhost"):
            continue
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        for cand in candidates:
            if cand.version == network.version and cand in network:
                return True
    return False


def _extract_client_ip(
    websocket: WebSocket,
    trusted_proxies: Sequence[str] = DEFAULT_TRUSTED_PROXIES,
) -> str:
    """Extract viewer IP, trusting proxy headers only from configured trusted proxies."""
    direct_host = websocket.client.host if websocket.client else "unknown"
    if _is_trusted_proxy(direct_host, trusted_proxies):
        cf_ip = websocket.headers.get("cf-connecting-ip")
        if cf_ip and cf_ip.strip():
            return cf_ip.strip()
        forwarded = websocket.headers.get("x-forwarded-for")
        if forwarded:
            first_ip = forwarded.split(",", 1)[0].strip()
            if first_ip:
                return first_ip
        real_ip = websocket.headers.get("x-real-ip")
        if real_ip and real_ip.strip():
            return real_ip.strip()
    return direct_host or "unknown"


def _cancel_timeout_task(timeout_tasks: dict[str, asyncio.Task[None]], session_id: str) -> None:
    task = timeout_tasks.pop(session_id, None)
    if task is not None and not task.done():
        task.cancel()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure a WebDesk FastAPI application instance."""
    resolved_settings = settings or load_settings()
    registry = Registry(
        rate_limit_max=resolved_settings.rate_limit_max,
        rate_limit_window=resolved_settings.rate_limit_window,
        max_sessions_per_host=resolved_settings.max_sessions_per_host,
    )
    timeout_tasks: dict[str, asyncio.Task[None]] = {}
    cf_turn_cache: dict[str, Any] = {"expires_at": 0.0, "servers": []}
    cf_turn_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            for task in list(timeout_tasks.values()):
                if not task.done():
                    task.cancel()
            timeout_tasks.clear()

    application = FastAPI(title="WebDesk Signaling Server", lifespan=lifespan)
    application.state.settings = resolved_settings
    application.state.registry = registry
    application.state.timeout_tasks = timeout_tasks

    @application.middleware("http")
    async def no_cache_static_middleware(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        path = request.url.path
        if not path.startswith("/api/") and path != "/ws" and (
            path == "/"
            or path.startswith("/js/")
            or path.endswith((".html", ".css", ".js"))
        ):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response

    @application.get("/api/ice-config")
    async def get_ice_config() -> JSONResponse:
        servers = build_ice_servers(resolved_settings)
        cf_key_id = resolved_settings.cf_turn_key_id.strip()
        cf_token = resolved_settings.cf_turn_api_token.strip()
        if cf_key_id and cf_token:
            async with cf_turn_lock:
                if time.monotonic() >= cf_turn_cache["expires_at"] or not cf_turn_cache["servers"]:
                    fetched = await asyncio.to_thread(
                        fetch_cloudflare_turn_ice_servers,
                        cf_key_id,
                        cf_token,
                        resolved_settings.turn_ttl,
                    )
                    if fetched:
                        cf_turn_cache["servers"] = fetched
                        cf_turn_cache["expires_at"] = time.monotonic() + 600.0
                if cf_turn_cache["servers"]:
                    servers.extend(dict(item) for item in cf_turn_cache["servers"])
        return JSONResponse(
            content={"iceServers": servers},
            headers={"Cache-Control": "no-store"},
        )

    @application.get("/api/health")
    async def get_health() -> dict[str, Any]:
        return {
            "status": "ok",
            "hosts_online": registry.hosts_online,
            "active_sessions": registry.active_session_count,
        }

    async def _run_consent_timeout(session_id: str, timeout_seconds: float) -> None:
        try:
            await asyncio.sleep(timeout_seconds)
        except asyncio.CancelledError:
            return
        finally:
            current = timeout_tasks.get(session_id)
            if current is asyncio.current_task():
                timeout_tasks.pop(session_id, None)

        session = registry.get_session(session_id)
        if session is None or session.status != "pending":
            return

        ended = registry.end_session(session_id)
        if ended is None:
            return

        await _send_safe(
            ended.viewer_ws,
            {
                "type": "error",
                "code": "timeout",
                "message": "Host did not respond in time",
            },
        )
        await _send_safe(
            ended.host_ws,
            {
                "type": "session_ended",
                "session_id": session_id,
                "reason": "timeout",
            },
        )

    async def _cleanup_disconnect(websocket: WebSocket) -> None:
        notifications = registry.disconnect_websocket(websocket)
        for peer_ws, sess_id, reason in notifications:
            _cancel_timeout_task(timeout_tasks, sess_id)
            await _send_safe(
                peer_ws,
                {
                    "type": "session_ended",
                    "session_id": sess_id,
                    "reason": reason,
                },
            )

    @application.websocket("/ws")
    async def signaling_ws(websocket: WebSocket) -> None:
        await websocket.accept()
        client_ip = _extract_client_ip(websocket, resolved_settings.trusted_proxies)

        try:
            while True:
                raw_text = await websocket.receive_text()
                try:
                    msg = json.loads(raw_text)
                except json.JSONDecodeError:
                    await _send_safe(
                        websocket,
                        {
                            "type": "error",
                            "code": "invalid_json",
                            "message": "Invalid JSON payload",
                        },
                    )
                    continue

                if not isinstance(msg, dict):
                    await _send_safe(
                        websocket,
                        {
                            "type": "error",
                            "code": "invalid_message",
                            "message": "Message must be a JSON object",
                        },
                    )
                    continue

                msg_type = msg.get("type")

                if msg_type == "ping":
                    await _send_safe(websocket, {"type": "pong"})
                    continue

                if msg_type == "register_host":
                    raw_desk_id = msg.get("desk_id", "")
                    norm_id = normalize_desk_id(raw_desk_id)
                    if norm_id is None:
                        await _send_safe(
                            websocket,
                            {
                                "type": "error",
                                "code": "invalid_id",
                                "message": "Desk ID must be a 9-digit number",
                            },
                        )
                        continue

                    hostname = str(msg.get("hostname") or "Host")[:128]
                    has_password = bool(msg.get("has_password", False))
                    try:
                        host_entry, replaced_ws, ended_notifications = (
                            registry.register_host_with_notifications(
                                norm_id,
                                websocket,
                                hostname=hostname,
                                has_password=has_password,
                            )
                        )
                    except RegistryError as exc:
                        await _send_safe(
                            websocket,
                            {"type": "error", "code": exc.code, "message": exc.message},
                        )
                        continue

                    for peer_ws, sess_id, reason in ended_notifications:
                        _cancel_timeout_task(timeout_tasks, sess_id)
                        await _send_safe(
                            peer_ws,
                            {
                                "type": "session_ended",
                                "session_id": sess_id,
                                "reason": reason,
                            },
                        )

                    if replaced_ws is not None:
                        try:
                            await replaced_ws.close(code=4001, reason="Superseded by new host")
                        except Exception:
                            pass

                    await _send_safe(
                        websocket,
                        {
                            "type": "registered",
                            "ok": True,
                            "desk_id": host_entry.desk_id,
                        },
                    )
                    continue

                if msg_type == "query_hosts":
                    raw_ids = msg.get("desk_ids")
                    if not isinstance(raw_ids, list):
                        await _send_safe(
                            websocket,
                            {
                                "type": "error",
                                "code": "invalid_message",
                                "message": "desk_ids must be a list",
                            },
                        )
                        continue
                    hosts_map: dict[str, dict[str, Any]] = {}
                    for item in raw_ids[:20]:
                        norm = normalize_desk_id(str(item))
                        if norm is None:
                            continue
                        host_entry = registry.get_host(norm)
                        if host_entry is not None:
                            hosts_map[norm] = {
                                "online": True,
                                "host_name": host_entry.hostname,
                            }
                        else:
                            hosts_map[norm] = {"online": False, "host_name": ""}
                    await _send_safe(websocket, {"type": "hosts_info", "hosts": hosts_map})
                    continue

                if msg_type == "connect_request":
                    raw_desk_id = msg.get("desk_id", "")
                    viewer_name = str(msg.get("viewer_name") or "Viewer")[:128]
                    raw_password = msg.get("password")
                    password = str(raw_password) if raw_password is not None else None
                    raw_auth_token = msg.get("auth_token")
                    auth_token = (
                        str(raw_auth_token).strip()[:256]
                        if isinstance(raw_auth_token, str) and raw_auth_token.strip()
                        else None
                    )

                    try:
                        session = registry.create_session(
                            raw_desk_id,
                            websocket,
                            viewer_name=viewer_name,
                            viewer_ip=client_ip,
                        )
                    except RegistryError as exc:
                        await _send_safe(
                            websocket,
                            {"type": "error", "code": exc.code, "message": exc.message},
                        )
                        continue

                    host_entry = registry.get_host(session.desk_id)
                    pending_payload: dict[str, Any] = {
                        "type": "request_pending",
                        "session_id": session.session_id,
                        "desk_id": session.desk_id,
                    }
                    if host_entry is not None and host_entry.hostname:
                        pending_payload["host_name"] = host_entry.hostname
                    await _send_safe(websocket, pending_payload)

                    incoming_payload: dict[str, Any] = {
                        "type": "incoming_request",
                        "session_id": session.session_id,
                        "viewer_name": session.viewer_name,
                        "viewer_ip": session.viewer_ip,
                        "password": password,
                    }
                    if auth_token is not None:
                        incoming_payload["auth_token"] = auth_token

                    delivered = await _send_safe(session.host_ws, incoming_payload)
                    if not delivered:
                        host_ws = session.host_ws
                        ended_new = registry.end_session(session.session_id)
                        await _cleanup_disconnect(host_ws)
                        if ended_new is not None:
                            await _send_safe(
                                websocket,
                                {
                                    "type": "error",
                                    "code": "host_not_found",
                                    "message": "Target host is no longer connected",
                                },
                            )
                        continue

                    cur = registry.get_session(session.session_id)
                    if cur is not None and cur.status == "pending":
                        timeout_tasks[session.session_id] = asyncio.create_task(
                            _run_consent_timeout(
                                session.session_id,
                                resolved_settings.consent_timeout,
                            )
                        )
                    continue

                if msg_type == "connect_response":
                    session_id = str(msg.get("session_id") or "")
                    accepted = bool(msg.get("accepted", False))
                    reason = str(msg.get("reason") or "")

                    try:
                        if accepted:
                            session = registry.accept_session(session_id, websocket)
                        else:
                            session = registry.reject_session(session_id, websocket)
                    except RegistryError as exc:
                        await _send_safe(
                            websocket,
                            {"type": "error", "code": exc.code, "message": exc.message},
                        )
                        continue

                    _cancel_timeout_task(timeout_tasks, session.session_id)

                    if accepted:
                        raw_auth_token = msg.get("auth_token")
                        auth_token = (
                            str(raw_auth_token).strip()[:256]
                            if isinstance(raw_auth_token, str) and raw_auth_token.strip()
                            else None
                        )
                        resp_payload: dict[str, Any] = {
                            "type": "connect_response",
                            "session_id": session.session_id,
                            "accepted": True,
                            "reason": "",
                        }
                        if auth_token is not None:
                            resp_payload["auth_token"] = auth_token
                        await _send_safe(session.viewer_ws, resp_payload)
                    else:
                        reason_lower = reason.lower()
                        if "password" in reason_lower or "auth" in reason_lower:
                            registry.record_failed_attempt(session.viewer_ip)
                        await _send_safe(
                            session.viewer_ws,
                            {
                                "type": "connect_response",
                                "session_id": session.session_id,
                                "accepted": False,
                                "reason": reason,
                            },
                        )
                    continue

                if msg_type in ("sdp_offer", "sdp_answer", "ice_candidate"):
                    session_id = str(msg.get("session_id") or "")
                    session = registry.get_session(session_id)
                    if session is None:
                        await _send_safe(
                            websocket,
                            {
                                "type": "error",
                                "code": "session_not_found",
                                "message": "Session does not exist",
                            },
                        )
                        continue

                    peer_ws = session.other_peer(websocket)
                    if peer_ws is None:
                        await _send_safe(
                            websocket,
                            {
                                "type": "error",
                                "code": "unauthorized",
                                "message": "WebSocket is not a participant of this session",
                            },
                        )
                        continue

                    if session.status != "active":
                        await _send_safe(
                            websocket,
                            {
                                "type": "error",
                                "code": "session_not_active",
                                "message": "Session must be active before exchanging WebRTC signaling",
                            },
                        )
                        continue

                    if msg_type == "sdp_offer":
                        if websocket is not session.viewer_ws:
                            await _send_safe(
                                websocket,
                                {
                                    "type": "error",
                                    "code": "unauthorized",
                                    "message": "Only the viewer can send sdp_offer",
                                },
                            )
                            continue
                        relay_payload = {
                            "type": "sdp_offer",
                            "session_id": session.session_id,
                            "sdp": msg.get("sdp"),
                            "sdp_type": msg.get("sdp_type", "offer"),
                        }
                    elif msg_type == "sdp_answer":
                        if websocket is not session.host_ws:
                            await _send_safe(
                                websocket,
                                {
                                    "type": "error",
                                    "code": "unauthorized",
                                    "message": "Only the host can send sdp_answer",
                                },
                            )
                            continue
                        relay_payload = {
                            "type": "sdp_answer",
                            "session_id": session.session_id,
                            "sdp": msg.get("sdp"),
                            "sdp_type": msg.get("sdp_type", "answer"),
                        }
                    else:
                        relay_payload = {
                            "type": "ice_candidate",
                            "session_id": session.session_id,
                            "candidate": msg.get("candidate"),
                        }

                    await _send_safe(peer_ws, relay_payload)
                    continue

                if msg_type == "end_session":
                    has_session_id = "session_id" in msg and msg["session_id"] is not None
                    if not has_session_id:
                        caller_host = registry.get_host_by_ws(websocket)
                        if caller_host is not None and len(caller_host.session_ids) > 1:
                            await _send_safe(
                                websocket,
                                {
                                    "type": "error",
                                    "code": "session_id_required",
                                    "message": "session_id is required when host has multiple active sessions",
                                },
                            )
                            continue
                    session = (
                        registry.get_session(str(msg["session_id"]))
                        if has_session_id
                        else registry.get_session_by_ws(websocket)
                    )
                    if session is None:
                        await _send_safe(
                            websocket,
                            {
                                "type": "error",
                                "code": "session_not_found",
                                "message": "Session does not exist",
                            },
                        )
                        continue

                    peer_ws = session.other_peer(websocket)
                    if peer_ws is None:
                        await _send_safe(
                            websocket,
                            {
                                "type": "error",
                                "code": "unauthorized",
                                "message": "WebSocket is not a participant of this session",
                            },
                        )
                        continue

                    _cancel_timeout_task(timeout_tasks, session.session_id)
                    registry.end_session(session.session_id)
                    reason = str(msg.get("reason") or "ended_by_peer")
                    await _send_safe(
                        peer_ws,
                        {
                            "type": "session_ended",
                            "session_id": session.session_id,
                            "reason": reason,
                        },
                    )
                    continue

                await _send_safe(
                    websocket,
                    {
                        "type": "error",
                        "code": "unknown_type",
                        "message": f"Unknown message type: {msg_type!r}",
                    },
                )
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.exception("Unexpected error in signaling WebSocket: %s", exc)
        finally:
            await _cleanup_disconnect(websocket)

    web_dir = Path(resolved_settings.web_dir)
    if web_dir.is_dir():
        application.mount(
            "/",
            StaticFiles(directory=str(web_dir), html=True),
            name="static",
        )

    return application


app = create_app()


if __name__ == "__main__":
    import uvicorn

    runtime_settings = load_settings()
    uvicorn.run(
        "server.main:app",
        host=runtime_settings.host,
        port=runtime_settings.port,
        reload=False,
    )

