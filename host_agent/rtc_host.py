"""WebRTC and WebSocket signaling host engine for WebDesk."""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import os
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import websockets
from aiortc import (
    RTCConfiguration,
    RTCIceCandidate,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.codecs import get_encoder as aiortc_get_encoder
from aiortc.sdp import candidate_from_sdp
from websockets.exceptions import ConnectionClosed

from .capture import QUALITY_PRESETS, ScreenVideoTrack, configure_high_bitrate_codecs
from .config import HostConfig, default_transfers_dir
from .file_transfer import attach_file_channel
from .input_win32 import Win32InputInjector

logger = logging.getLogger(__name__)

DEFAULT_STUN_URL = "stun:stun.l.google.com:19302"
DEFAULT_CONSENT_TIMEOUT = 28.0
DEFAULT_MAX_SESSIONS = 4
HEARTBEAT_INTERVAL = 25.0
ICE_CACHE_TTL = 600.0


def normalize_signaling_url(raw: str, *, default_port: int = 17890) -> str:
    """Normalize a user-entered host/HTTP/WS address into a canonical ws(s)://.../ws URL."""
    if not isinstance(raw, str) or not raw.strip():
        return f"ws://localhost:{default_port}/ws"

    text = raw.strip()
    if "://" not in text:
        authority = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if authority.startswith("["):
            end_bracket = authority.find("]")
            host_only = authority[: end_bracket + 1] if end_bracket != -1 else authority
            has_port = end_bracket != -1 and authority[end_bracket + 1 :].startswith(":")
            bare_ip = host_only.strip("[]")
        else:
            if ":" in authority:
                host_only, _, _port = authority.rpartition(":")
                has_port = True
            else:
                host_only = authority
                has_port = False
            bare_ip = host_only

        host_lower = host_only.lower()
        is_loopback_name = host_lower in ("localhost", "127.0.0.1", "::1", "[::1]")
        is_private_or_loopback = is_loopback_name
        if not is_private_or_loopback:
            try:
                addr = ipaddress.ip_address(bare_ip)
                is_private_or_loopback = addr.is_private or addr.is_loopback
            except ValueError:
                is_private_or_loopback = False

        if is_private_or_loopback:
            scheme = "ws"
            if is_loopback_name and not has_port:
                rest = text[len(authority) :]
                text = f"{authority}:{default_port}{rest}"
        else:
            scheme = "wss"
        text = f"{scheme}://{text}"

    parts = urlsplit(text)
    scheme_lower = parts.scheme.lower()
    if scheme_lower == "http":
        ws_scheme = "ws"
    elif scheme_lower == "https":
        ws_scheme = "wss"
    elif scheme_lower in ("ws", "wss"):
        ws_scheme = scheme_lower
    else:
        ws_scheme = "wss"

    path = parts.path or ""
    if path in ("", "/"):
        norm_path = "/ws"
    elif path.endswith("/ws"):
        norm_path = path
    else:
        norm_path = f"{path.rstrip('/')}/ws"

    return urlunsplit((ws_scheme, parts.netloc, norm_path, parts.query, parts.fragment))


def is_local_signaling_url(server_url: str) -> bool:
    """Return True when the signaling URL targets localhost / loopback."""
    host = (urlsplit(normalize_signaling_url(server_url)).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1", "")


def derive_viewer_url(server_url: str) -> str:
    """Convert a signaling URL into the matching http(s) Web Viewer URL."""
    parts = urlsplit(normalize_signaling_url(server_url))
    http_scheme = "https" if parts.scheme.lower() == "wss" else "http"
    path = parts.path or ""
    if path.endswith("/ws"):
        base_path = path[:-3]
    else:
        base_path = path.rstrip("/")
    return urlunsplit((http_scheme, parts.netloc, base_path, "", ""))


def default_max_sessions() -> int:
    """Return configured host max sessions from WEBDESK_MAX_SESSIONS_PER_HOST env var."""
    raw = os.environ.get("WEBDESK_MAX_SESSIONS_PER_HOST")
    if raw is None or not raw.strip():
        return DEFAULT_MAX_SESSIONS
    try:
        return max(1, int(raw.strip()))
    except ValueError:
        logger.warning(
            "Invalid WEBDESK_MAX_SESSIONS_PER_HOST=%r; falling back to %d",
            raw,
            DEFAULT_MAX_SESSIONS,
        )
        return DEFAULT_MAX_SESSIONS


@dataclass
class _PeerSession:
    session_id: str
    viewer_name: str
    viewer_ip: str
    pc: RTCPeerConnection
    track: ScreenVideoTrack
    injector: Win32InputInjector
    pending_ice: list[RTCIceCandidate | None] = field(default_factory=list)
    file_controller: Any | None = None
    send_screen_info_fn: Callable[[], None] | None = None


def derive_ice_config_url(server_url: str) -> str:
    """Convert ws(s)://host:port/ws signaling URL to http(s)://host:port/api/ice-config."""
    parts = urlsplit(server_url.strip())
    scheme_map = {"ws": "http", "wss": "https", "http": "http", "https": "https"}
    http_scheme = scheme_map.get(parts.scheme.lower(), "http")

    path = parts.path or ""
    if path.endswith("/ws"):
        base_path = path[:-3]
    else:
        base_path = path.rstrip("/")
    ice_path = f"{base_path}/api/ice-config" if base_path else "/api/ice-config"
    return urlunsplit((http_scheme, parts.netloc, ice_path, "", ""))


def _parse_ice_server_dicts(raw_list: Any) -> list[RTCIceServer]:
    servers: list[RTCIceServer] = []
    if isinstance(raw_list, list):
        for item in raw_list:
            if not isinstance(item, dict) or "urls" not in item:
                continue
            urls = item["urls"]
            if not isinstance(urls, (str, list)) or not urls:
                continue
            kwargs: dict[str, Any] = {"urls": urls}
            if item.get("username") is not None:
                kwargs["username"] = str(item["username"])
            if item.get("credential") is not None:
                kwargs["credential"] = str(item["credential"])
            if item.get("credentialType") is not None:
                kwargs["credentialType"] = str(item["credentialType"])
            servers.append(RTCIceServer(**kwargs))
    if not servers:
        servers.append(RTCIceServer(urls=DEFAULT_STUN_URL))
    return servers


def fetch_ice_servers(server_url: str, timeout: float = 4.0) -> list[RTCIceServer]:
    """Synchronously fetch ICE server configuration from the signaling server."""
    url = derive_ice_config_url(server_url)
    try:
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) WebDeskHost/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Unexpected status {resp.status} from {url}")
            payload = json.loads(resp.read().decode("utf-8"))
        return _parse_ice_server_dicts(payload.get("iceServers"))
    except (OSError, ValueError, urllib.error.URLError, RuntimeError) as exc:
        logger.warning("Failed to fetch ICE config from %s (%s); using default STUN", url, exc)
        return [RTCIceServer(urls=DEFAULT_STUN_URL)]


def parse_ice_candidate(raw: Any) -> tuple[bool, RTCIceCandidate | None]:
    """Parse a browser RTCIceCandidate JSON payload into (is_valid, RTCIceCandidate | None)."""
    if raw is None:
        return True, None
    if not isinstance(raw, dict):
        return False, None

    cand_text = raw.get("candidate")
    if cand_text is None or str(cand_text).strip() == "":
        return True, None

    sdp_str = str(cand_text).strip()
    if sdp_str.startswith("a="):
        sdp_str = sdp_str[2:]
    if sdp_str.startswith("candidate:"):
        sdp_str = sdp_str[len("candidate:") :]

    sdp_mid = raw.get("sdpMid")
    sdp_mline_index = raw.get("sdpMLineIndex")
    if sdp_mid is None and sdp_mline_index is None:
        return False, None

    try:
        candidate = candidate_from_sdp(sdp_str)
    except Exception as exc:
        logger.debug("Ignoring malformed ICE candidate %r: %s", cand_text, exc)
        return False, None

    candidate.sdpMid = str(sdp_mid) if sdp_mid is not None else None
    candidate.sdpMLineIndex = int(sdp_mline_index) if sdp_mline_index is not None else None
    return True, candidate


def _extract_encoder_settings(track: Any) -> dict[str, int]:
    """Read encoder profile settings from track with safe fallback for minimal fakes."""
    if hasattr(track, "encoder_settings"):
        return dict(track.encoder_settings())
    return {"bitrate": int(getattr(track, "bitrate", 10_000_000))}


def _make_congestion_checker(sender: Any) -> Callable[[], bool]:
    """Return a per-sender congestion callback driven by NACK spikes and RTCP fractionLost."""
    state = getattr(sender, "_webdesk_loss_state", None)
    if state is None:
        state = {
            "last_nack": int(getattr(sender, "_RTCRtpSender__nack_count", 0) or 0),
            "last_nack_at": float("-inf"),
        }
        setattr(sender, "_webdesk_loss_state", state)

    def _has_congestion() -> bool:
        now = time.monotonic()
        cur_nack = int(getattr(sender, "_RTCRtpSender__nack_count", 0) or 0)
        if cur_nack > state["last_nack"]:
            state["last_nack"] = cur_nack
            state["last_nack_at"] = now
        elif cur_nack < state["last_nack"]:
            state["last_nack"] = cur_nack
        if now - state["last_nack_at"] <= 5.0:
            return True

        stats = getattr(sender, "_RTCRtpSender__stats", None)
        if stats:
            items = stats.values() if hasattr(stats, "values") else ()
            for stat in items:
                if getattr(stat, "type", None) == "remote-inbound-rtp":
                    frac = getattr(stat, "fractionLost", 0.0)
                    if frac is not None and float(frac) > 0.02:
                        return True
        return False

    return _has_congestion


def _attach_transport_pacer(sender: Any) -> None:
    """Pace large contiguous IDR bursts on sender.transport without delaying P-frames."""
    transport = getattr(sender, "transport", None)
    if transport is None or getattr(transport, "_webdesk_paced", False):
        return
    orig_send = getattr(transport, "_send_rtp", None)
    if orig_send is None:
        return

    burst_state = {"last_at": 0.0, "count": 0}

    async def _paced_send_rtp(data: bytes) -> None:
        now = time.monotonic()
        if burst_state["last_at"] > 0.0 and (now - burst_state["last_at"]) < 0.002:
            burst_state["count"] += 1
        else:
            burst_state["count"] = 1
        burst_state["last_at"] = now
        if burst_state["count"] % 40 == 0:
            await asyncio.sleep(0)
            burst_state["last_at"] = time.monotonic()
        return await orig_send(data)

    transport._send_rtp = _paced_send_rtp
    setattr(transport, "_webdesk_paced", True)


def _sync_encoder(
    enc: Any,
    cfg: dict[str, int],
    congestion_cb: Callable[[], bool] | None = None,
) -> None:
    """Apply WebDesk encoder profile (or target_bitrate fallback) to an aiortc encoder."""
    if congestion_cb is not None and hasattr(enc, "apply_webdesk_profile"):
        setattr(enc, "_webdesk_has_congestion", congestion_cb)
    if hasattr(enc, "apply_webdesk_profile"):
        enc.apply_webdesk_profile(cfg)
    elif hasattr(enc, "target_bitrate") and "bitrate" in cfg:
        enc.target_bitrate = int(cfg["bitrate"])


def _apply_sender_quality(
    pc: RTCPeerConnection,
    track: Any,
    *,
    force_keyframe: bool = False,
) -> None:
    """Sync active video RTCRtpSender encoder(s), loss callback, pacing, and frame-0 hook."""
    settings = _extract_encoder_settings(track)
    for sender in pc.getSenders():
        kind = getattr(sender, "kind", None) or (
            sender.track.kind if getattr(sender, "track", None) is not None else None
        )
        if kind != "video":
            continue

        setattr(sender, "_webdesk_track", track)
        congestion_cb = _make_congestion_checker(sender)
        _attach_transport_pacer(sender)

        encoder = getattr(sender, "_RTCRtpSender__encoder", None)
        if encoder is not None:
            try:
                _sync_encoder(encoder, settings, congestion_cb=congestion_cb)
            except Exception as exc:
                logger.debug("Failed to sync encoder profile: %s", exc)
        else:
            codec = getattr(sender, "_RTCRtpSender__codec", None)
            if codec is not None:
                try:
                    enc = aiortc_get_encoder(codec)
                    _sync_encoder(enc, settings, congestion_cb=congestion_cb)
                    setattr(sender, "_RTCRtpSender__encoder", enc)
                except Exception as exc:
                    logger.debug("Failed to pre-initialize sender encoder: %s", exc)

        if not getattr(sender, "_webdesk_hooked", False):
            orig_next = getattr(sender, "_next_encoded_frame", None)
            if orig_next is not None:

                async def _wrapped_next_encoded_frame(
                    codec: Any,
                    tr: Any,
                    _orig: Any = orig_next,
                    _sender: Any = sender,
                    _fallback_track: Any = track,
                    _congestion_cb: Callable[[], bool] = congestion_cb,
                ) -> Any:
                    if getattr(_sender, "_RTCRtpSender__encoder", None) is None:
                        try:
                            enc = aiortc_get_encoder(codec)
                            active_track = getattr(_sender, "_webdesk_track", _fallback_track)
                            _sync_encoder(
                                enc,
                                _extract_encoder_settings(active_track),
                                congestion_cb=_congestion_cb,
                            )
                            setattr(_sender, "_RTCRtpSender__encoder", enc)
                        except Exception as exc:
                            logger.debug("Failed to sync frame-0 encoder: %s", exc)
                    return await _orig(codec, tr)

                sender._next_encoded_frame = _wrapped_next_encoded_frame
                setattr(sender, "_webdesk_hooked", True)

        if force_keyframe and hasattr(sender, "_send_keyframe"):
            try:
                sender._send_keyframe()
            except Exception as exc:
                logger.debug("Failed to request keyframe on sender: %s", exc)


def _apply_sender_bitrate(pc: RTCPeerConnection, bitrate: int) -> None:
    """Apply target bitrate to video RTCRtpSender and its active encoder."""
    for sender in pc.getSenders():
        kind = getattr(sender, "kind", None) or (
            sender.track.kind if getattr(sender, "track", None) is not None else None
        )
        if kind != "video":
            continue
        if hasattr(sender, "_RTCRtpSender__bitrate"):
            try:
                setattr(sender, "_RTCRtpSender__bitrate", int(bitrate))
            except Exception:
                pass
        encoder = getattr(sender, "_RTCRtpSender__encoder", None)
        if encoder is not None and hasattr(encoder, "target_bitrate"):
            try:
                encoder.target_bitrate = int(bitrate)
            except Exception as exc:
                logger.debug("Failed to update encoder target_bitrate: %s", exc)


def _inject_video_bandwidth_sdp(sdp: str, kbps: int) -> str:
    """Inject b=AS:<kbps> inside the m=video section if not already present."""
    if not sdp or kbps <= 0:
        return sdp

    line_sep = "\r\n" if "\r\n" in sdp else "\n"
    had_trailing_nl = sdp.endswith(("\r\n", "\n"))
    lines = sdp.splitlines()

    video_idx: int | None = None
    c_idx: int | None = None
    has_b_as = False
    in_video = False

    for i, line in enumerate(lines):
        if line.startswith("m="):
            if in_video:
                break
            if line.startswith("m=video "):
                in_video = True
                video_idx = i
        elif in_video:
            if line.startswith("c=IN ") and c_idx is None:
                c_idx = i
            elif line.startswith("b=AS:"):
                has_b_as = True

    if video_idx is not None and not has_b_as:
        insert_at = (c_idx if c_idx is not None else video_idx) + 1
        lines.insert(insert_at, f"b=AS:{int(kbps)}")

    result = line_sep.join(lines)
    if had_trailing_nl and not result.endswith(line_sep):
        result += line_sep
    return result


def attach_control_channel(
    channel: Any,
    track: ScreenVideoTrack,
    injector: Win32InputInjector,
    pc: RTCPeerConnection | None = None,
    file_transfer_enabled_fn: Callable[[], bool] | None = None,
) -> Callable[[], None]:
    """Wire WebRTC 'control' DataChannel events and return send_screen_info callback."""
    switch_lock = asyncio.Lock()
    bg_tasks: set[asyncio.Task[None]] = set()
    closed = False

    def send_screen_info() -> None:
        if closed or getattr(channel, "readyState", None) != "open":
            return
        try:
            payload = {
                "type": "screen_info",
                **track.screen_info(),
                "file_transfer_enabled": (
                    bool(file_transfer_enabled_fn())
                    if file_transfer_enabled_fn is not None
                    else True
                ),
            }
            channel.send(json.dumps(payload))
        except Exception as exc:
            logger.debug("Failed to send screen_info on DataChannel: %s", exc)

    async def _do_set_monitor(mon_idx: int) -> None:
        async with switch_lock:
            if closed:
                return
            try:
                injector.release_all()
            except Exception as exc:
                logger.debug("Error releasing keys before monitor switch: %s", exc)
            try:
                await asyncio.to_thread(track.set_monitor, mon_idx)
            except Exception as exc:
                logger.warning("Failed to switch capture monitor to %r: %s", mon_idx, exc)
                send_screen_info()
                return
            if closed:
                return
            if pc is not None:
                _apply_sender_quality(pc, track, force_keyframe=True)
            send_screen_info()

    if getattr(channel, "readyState", None) == "open":
        send_screen_info()
    else:
        @channel.on("open")
        def _on_open() -> None:
            send_screen_info()

    last_uipi_warning_at = float("-inf")

    @channel.on("message")
    def _on_message(message: str | bytes) -> None:
        nonlocal last_uipi_warning_at
        if closed:
            return
        try:
            text = message.decode("utf-8") if isinstance(message, bytes) else message
            data = json.loads(text)
        except Exception as exc:
            logger.debug("Ignoring non-JSON DataChannel message: %s", exc)
            return

        if not isinstance(data, dict):
            return

        msg_type = data.get("type")
        if msg_type == "get_screen_info":
            send_screen_info()
            return

        if msg_type == "set_monitor":
            raw_mon = data.get("monitor")
            if isinstance(raw_mon, bool):
                return
            try:
                mon_idx = int(raw_mon)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                logger.debug("Ignoring invalid monitor index %r", raw_mon)
                return
            task = asyncio.create_task(_do_set_monitor(mon_idx))
            bg_tasks.add(task)
            task.add_done_callback(bg_tasks.discard)
            return

        if msg_type == "set_quality":
            preset = str(data.get("preset") or data.get("quality") or "").strip().lower()
            if preset in QUALITY_PRESETS:
                track.set_quality(preset)
                if pc is not None:
                    _apply_sender_quality(pc, track, force_keyframe=True)
                send_screen_info()
            else:
                logger.debug("Ignoring unknown quality preset %r", preset)
            return

        if msg_type in ("type_text", "paste_text"):
            payload_text = data.get("text")
            if isinstance(payload_text, str):
                logger.info("Received %s (%d chars)", msg_type, len(payload_text))

        try:
            injector.handle_event(data)
        except Exception as exc:
            logger.exception("Error injecting control event %r: %s", msg_type, exc)
            return

        if getattr(injector, "last_send_blocked", False):
            now = time.monotonic()
            if now - last_uipi_warning_at >= 5.0:
                last_uipi_warning_at = now
                if getattr(channel, "readyState", None) == "open":
                    try:
                        channel.send(
                            json.dumps(
                                {
                                    "type": "input_warning",
                                    "code": "uipi_blocked",
                                    "message": "Cửa sổ đang chọn trên máy Host chạy quyền Admin — hãy chạy WebDeskHost.exe bằng Run as Administrator.",
                                }
                            )
                        )
                    except Exception as exc:
                        logger.debug("Failed to send input_warning on DataChannel: %s", exc)

    @channel.on("close")
    def _on_close() -> None:
        nonlocal closed
        closed = True
        for task in list(bg_tasks):
            task.cancel()
        bg_tasks.clear()
        injector.release_all()

    return send_screen_info


class RTCHostAgent:
    """Manages signaling WebSocket connection, consent flow, and multiple WebRTC peer sessions."""

    def __init__(
        self,
        config: HostConfig,
        *,
        quality: str = "high",
        auto_accept: bool = False,
        consent_timeout: float = DEFAULT_CONSENT_TIMEOUT,
        max_sessions: int | None = None,
        on_status_change: Callable[[str, str], None] | None = None,
        on_session_change: Callable[[bool, dict[str, Any] | None], None] | None = None,
        on_consent_request: Callable[[str, str, str], Awaitable[bool] | bool] | None = None,
        on_consent_cancelled: Callable[[str], None] | None = None,
        track_factory: Callable[[str], ScreenVideoTrack] | None = None,
        injector_factory: Callable[[ScreenVideoTrack], Win32InputInjector] | None = None,
        ice_servers: list[RTCIceServer] | None = None,
    ) -> None:
        if quality not in QUALITY_PRESETS:
            raise ValueError(f"Unknown quality preset {quality!r}")

        self.config = config
        self.quality = quality
        self.auto_accept = auto_accept
        self.consent_timeout = consent_timeout
        self.max_sessions = (
            default_max_sessions() if max_sessions is None else max(1, int(max_sessions))
        )

        self._on_status_change = on_status_change
        self._on_session_change = on_session_change
        self._on_consent_request = on_consent_request
        self._on_consent_cancelled = on_consent_cancelled
        self._track_factory = track_factory or (lambda q: ScreenVideoTrack(quality=q))
        self._injector_factory = injector_factory or (
            lambda tr: Win32InputInjector(
                monitor_rect=lambda: tr.monitor_rect,
                virtual_rect=lambda: tr.virtual_rect,
            )
        )

        self._stop_event = asyncio.Event()
        self._reconnect_requested = False
        self._ws: Any | None = None
        self._ws_send_lock = asyncio.Lock()

        self._ice_servers_pinned = ice_servers is not None
        self._ice_servers: list[RTCIceServer] = (
            list(ice_servers) if ice_servers is not None else [RTCIceServer(urls=DEFAULT_STUN_URL)]
        )
        self._ice_fetched_at: float = 0.0
        self._sessions: dict[str, _PeerSession] = {}
        self._pending_consents: dict[str, asyncio.Task[None]] = {}
        self._had_emitted_active: bool = False

    @property
    def active_session_count(self) -> int:
        return len(self._sessions)

    @property
    def _active_session_id(self) -> str | None:
        return next(iter(self._sessions), None)

    @property
    def _pending_session_id(self) -> str | None:
        return next(iter(self._pending_consents), None)

    @property
    def _pc(self) -> RTCPeerConnection | None:
        peer = next(iter(self._sessions.values()), None)
        return peer.pc if peer is not None else None

    @property
    def _track(self) -> ScreenVideoTrack | None:
        peer = next(iter(self._sessions.values()), None)
        return peer.track if peer is not None else None

    @property
    def _injector(self) -> Win32InputInjector | None:
        peer = next(iter(self._sessions.values()), None)
        return peer.injector if peer is not None else None

    def _emit_status(self, status: str, detail: str = "") -> None:
        if self._on_status_change is not None:
            try:
                self._on_status_change(status, detail)
            except Exception as exc:
                logger.debug("on_status_change callback error: %s", exc)

    def _emit_session(self, active: bool, viewer_info: dict[str, Any] | None) -> None:
        if self._on_session_change is not None:
            try:
                self._on_session_change(active, viewer_info)
            except Exception as exc:
                logger.debug("on_session_change callback error: %s", exc)

    def _emit_consent_cancelled(self, session_id: str) -> None:
        if self._on_consent_cancelled is not None:
            try:
                self._on_consent_cancelled(session_id)
            except Exception as exc:
                logger.debug("on_consent_cancelled callback error: %s", exc)

    async def _send_ws(self, payload: dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None:
            return False
        try:
            text = json.dumps(payload)
            async with self._ws_send_lock:
                if self._ws is None:
                    return False
                await self._ws.send(text)
            return True
        except Exception as exc:
            logger.debug("WebSocket send failed (%s): %s", payload.get("type"), exc)
            return False

    def notify_file_transfer_changed(self) -> None:
        """Push updated file_transfer_enabled state to all active peer sessions immediately."""
        for peer in list(self._sessions.values()):
            if peer.send_screen_info_fn is not None:
                try:
                    peer.send_screen_info_fn()
                except Exception as exc:
                    logger.debug(
                        "Failed to refresh screen_info for session %s: %s",
                        peer.session_id,
                        exc,
                    )
            if peer.file_controller is not None:
                try:
                    peer.file_controller.notify_enabled_changed()
                except Exception as exc:
                    logger.debug(
                        "Failed to notify file controller for session %s: %s",
                        peer.session_id,
                        exc,
                    )

    async def refresh_registration(self) -> bool:
        """Send updated host metadata (such as has_password) over the active WebSocket."""
        return await self._send_ws(
            {
                "type": "register_host",
                "desk_id": self.config.desk_id,
                "hostname": self.config.effective_hostname,
                "has_password": bool(self.config.password_enabled),
            }
        )

    async def reconnect(self, server_url: str | None = None) -> None:
        """Reconnect to the signaling server immediately (optionally with a new URL)."""
        if server_url is not None and server_url.strip():
            self.config.server_url = server_url.strip()
        self._reconnect_requested = True
        await self.disconnect_session(reason="host_reconnecting")
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def stop(self) -> None:
        """Stop the host agent, tear down active WebRTC sessions, and close signaling."""
        self._stop_event.set()
        await self.disconnect_session(reason="host_shutdown")
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    def _notify_session_state(self) -> None:
        if self._sessions:
            sessions_list = [
                {
                    "session_id": peer.session_id,
                    "viewer_name": peer.viewer_name,
                    "viewer_ip": peer.viewer_ip,
                }
                for peer in self._sessions.values()
            ]
            first = sessions_list[0]
            self._had_emitted_active = True
            self._emit_session(
                True,
                {**first, "count": len(sessions_list), "sessions": sessions_list},
            )
        elif self._had_emitted_active:
            self._had_emitted_active = False
            self._emit_session(False, None)

    async def _teardown_peer(self, peer: _PeerSession) -> None:
        peer.pending_ice.clear()
        try:
            peer.injector.release_all()
        except Exception as exc:
            logger.debug("Error releasing injector keys on cleanup (%s): %s", peer.session_id, exc)
        try:
            await peer.pc.close()
        except Exception as exc:
            logger.debug("Error closing RTCPeerConnection (%s): %s", peer.session_id, exc)
        try:
            await asyncio.to_thread(peer.track.stop)
        except Exception as exc:
            logger.debug("Error stopping ScreenVideoTrack (%s): %s", peer.session_id, exc)

    async def disconnect_session(
        self,
        reason: str = "ended_by_host",
        session_id: str | None = None,
    ) -> None:
        """Terminate one active/pending session (or all sessions if session_id is None)."""
        if session_id is not None:
            if session_id in self._sessions or session_id in self._pending_consents:
                await self._send_ws(
                    {
                        "type": "end_session",
                        "session_id": session_id,
                        "reason": reason,
                    }
                )
            await self._cleanup_single_session(session_id)
            return

        all_ids = list(dict.fromkeys([*self._sessions.keys(), *self._pending_consents.keys()]))
        for sid in all_ids:
            await self._send_ws(
                {
                    "type": "end_session",
                    "session_id": sid,
                    "reason": reason,
                }
            )
        await self._cleanup_all_sessions()

    async def _cleanup_single_session(self, session_id: str) -> None:
        consent_task = self._pending_consents.pop(session_id, None)
        if consent_task is not None:
            if not consent_task.done() and consent_task is not asyncio.current_task():
                consent_task.cancel()
                try:
                    await consent_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            self._emit_consent_cancelled(session_id)

        peer = self._sessions.pop(session_id, None)
        if peer is not None:
            await self._teardown_peer(peer)
            self._notify_session_state()

    async def _cleanup_all_sessions(self) -> None:
        pending_items = list(self._pending_consents.items())
        self._pending_consents.clear()
        current_task = asyncio.current_task()
        for sid, consent_task in pending_items:
            if not consent_task.done() and consent_task is not current_task:
                consent_task.cancel()
                try:
                    await consent_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            self._emit_consent_cancelled(sid)

        peers = list(self._sessions.values())
        self._sessions.clear()
        for peer in peers:
            await self._teardown_peer(peer)

        if peers or self._had_emitted_active:
            self._notify_session_state()

    async def _ensure_fresh_ice_servers(self, *, force: bool = False) -> None:
        """Refresh ephemeral STUN/TURN credentials before expiry unless pinned."""
        if self._ice_servers_pinned:
            return
        now = time.monotonic()
        if force or self._ice_fetched_at <= 0.0 or (now - self._ice_fetched_at) >= ICE_CACHE_TTL:
            self._ice_servers = await asyncio.to_thread(fetch_ice_servers, self.config.server_url)
            self._ice_fetched_at = time.monotonic()

    async def _prepare_peer_connection(
        self,
        session_id: str,
        viewer_name: str,
        viewer_ip: str,
    ) -> None:
        track: ScreenVideoTrack | None = None
        injector: Win32InputInjector | None = None
        pc: RTCPeerConnection | None = None
        try:
            await self._ensure_fresh_ice_servers(force=False)
            configure_high_bitrate_codecs()
            track = self._track_factory(self.quality)
            injector = self._injector_factory(track)
            pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=self._ice_servers))
            pc.addTrack(track)
            _apply_sender_quality(pc, track)

            @pc.on("datachannel")
            def _on_datachannel(channel: Any) -> None:
                label = getattr(channel, "label", "")
                peer_entry = self._sessions.get(session_id)
                if label == "control":
                    send_fn = attach_control_channel(
                        channel,
                        track,
                        injector,
                        pc=pc,
                        file_transfer_enabled_fn=lambda: bool(self.config.file_transfer_enabled),
                    )
                    if peer_entry is not None and peer_entry.pc is pc:
                        peer_entry.send_screen_info_fn = send_fn
                elif label == "files":
                    controller = attach_file_channel(
                        channel,
                        is_enabled_fn=lambda: bool(self.config.file_transfer_enabled),
                        default_dir=default_transfers_dir(),
                    )
                    if peer_entry is not None and peer_entry.pc is pc:
                        peer_entry.file_controller = controller

            @pc.on("connectionstatechange")
            def _on_connectionstatechange() -> None:
                state = pc.connectionState
                logger.info("WebRTC connection state (%s): %s", session_id, state)
                peer_entry = self._sessions.get(session_id)
                if state == "failed" and peer_entry is not None and peer_entry.pc is pc:
                    asyncio.create_task(
                        self.disconnect_session(reason="webrtc_failed", session_id=session_id)
                    )
        except Exception:
            if injector is not None:
                try:
                    injector.release_all()
                except Exception:
                    pass
            if pc is not None:
                try:
                    await pc.close()
                except Exception:
                    pass
            if track is not None:
                try:
                    track.stop()
                except Exception:
                    pass
            raise

        self._sessions[session_id] = _PeerSession(
            session_id=session_id,
            viewer_name=viewer_name,
            viewer_ip=viewer_ip,
            pc=pc,
            track=track,
            injector=injector,
        )
        self._notify_session_state()

    async def _accept_session(
        self,
        session_id: str,
        viewer_name: str,
        viewer_ip: str,
        *,
        auth_token: str | None = None,
    ) -> None:
        if len(self._sessions) >= self.max_sessions:
            await self._reject_session(session_id, "host_busy")
            return

        try:
            await self._prepare_peer_connection(session_id, viewer_name, viewer_ip)
        except Exception as exc:
            logger.exception("Failed to initialize capture/WebRTC for session %s: %s", session_id, exc)
            await self._send_ws(
                {
                    "type": "connect_response",
                    "session_id": session_id,
                    "accepted": False,
                    "reason": "capture_unavailable",
                }
            )
            return

        resp_payload: dict[str, Any] = {
            "type": "connect_response",
            "session_id": session_id,
            "accepted": True,
            "reason": "",
        }
        if isinstance(auth_token, str) and auth_token:
            resp_payload["auth_token"] = auth_token
        sent = await self._send_ws(resp_payload)
        if not sent and (self._ws is None or self._stop_event.is_set()):
            await self._cleanup_single_session(session_id)

    async def _reject_session(self, session_id: str, reason: str) -> None:
        await self._send_ws(
            {
                "type": "connect_response",
                "session_id": session_id,
                "accepted": False,
                "reason": reason,
            }
        )

    async def _await_interactive_consent(
        self,
        session_id: str,
        viewer_name: str,
        viewer_ip: str,
    ) -> None:
        current_task = asyncio.current_task()
        accepted = False
        try:
            handler = self._on_consent_request
            if handler is None:
                if self._pending_consents.get(session_id) is current_task:
                    self._pending_consents.pop(session_id, None)
                    await self._reject_session(session_id, "no_consent_handler")
                return

            result = handler(session_id, viewer_name, viewer_ip)
            if inspect.isawaitable(result):
                accepted = bool(await asyncio.wait_for(result, timeout=self.consent_timeout))
            else:
                accepted = bool(result)
        except asyncio.TimeoutError:
            if self._pending_consents.get(session_id) is current_task:
                self._pending_consents.pop(session_id, None)
                self._emit_consent_cancelled(session_id)
                await self._reject_session(session_id, "timeout")
            return
        except asyncio.CancelledError:
            if self._pending_consents.get(session_id) is current_task:
                self._pending_consents.pop(session_id, None)
                self._emit_consent_cancelled(session_id)
            raise
        except Exception as exc:
            logger.exception("Consent handler error: %s", exc)
            if self._pending_consents.get(session_id) is current_task:
                self._pending_consents.pop(session_id, None)
                self._emit_consent_cancelled(session_id)
                await self._reject_session(session_id, "consent_error")
            return

        if self._pending_consents.get(session_id) is not current_task:
            return
        self._pending_consents.pop(session_id, None)

        if self._stop_event.is_set():
            return

        if accepted:
            if len(self._sessions) >= self.max_sessions:
                await self._reject_session(session_id, "host_busy")
                return
            await self._accept_session(session_id, viewer_name, viewer_ip)
        else:
            await self._reject_session(session_id, "declined_by_user")

    async def _handle_incoming_request(self, msg: dict[str, Any]) -> None:
        session_id = str(msg.get("session_id") or "")
        viewer_name = str(msg.get("viewer_name") or "Viewer")
        viewer_ip = str(msg.get("viewer_ip") or "unknown")
        password = msg.get("password")
        auth_token = msg.get("auth_token")

        if not session_id:
            return

        if session_id in self._sessions or session_id in self._pending_consents:
            return

        if len(self._sessions) + len(self._pending_consents) >= self.max_sessions:
            await self._reject_session(session_id, "host_busy")
            return

        if self.auto_accept:
            issued: str | None = None
            if self.config.password_enabled:
                if isinstance(password, str) and password != "" and self.config.verify_password(password):
                    issued = self.config.issue_auth_token()
                elif (
                    isinstance(auth_token, str)
                    and auth_token.strip() != ""
                    and self.config.verify_auth_token(auth_token)
                ):
                    issued = self.config.issue_auth_token()
            await self._accept_session(session_id, viewer_name, viewer_ip, auth_token=issued)
            return

        if self.config.password_enabled:
            if isinstance(password, str) and password != "":
                if self.config.verify_password(password):
                    issued = self.config.issue_auth_token()
                    await self._accept_session(session_id, viewer_name, viewer_ip, auth_token=issued)
                else:
                    await self._reject_session(session_id, "invalid_password")
                return
            if isinstance(auth_token, str) and auth_token.strip() != "":
                if self.config.verify_auth_token(auth_token):
                    issued = self.config.issue_auth_token()
                    await self._accept_session(session_id, viewer_name, viewer_ip, auth_token=issued)
                else:
                    await self._reject_session(session_id, "invalid_auth_token")
                return

        task = asyncio.create_task(
            self._await_interactive_consent(session_id, viewer_name, viewer_ip)
        )
        self._pending_consents[session_id] = task

    async def _handle_sdp_offer(self, msg: dict[str, Any]) -> None:
        session_id = str(msg.get("session_id") or "")
        peer = self._sessions.get(session_id)
        if peer is None:
            logger.warning("Ignoring sdp_offer for inactive session %r", session_id)
            return

        pc = peer.pc
        track = peer.track
        sdp = msg.get("sdp")
        sdp_type = str(msg.get("sdp_type") or "offer")
        if not isinstance(sdp, str) or not sdp:
            return

        try:
            await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=sdp_type))
            if self._sessions.get(session_id) is not peer:
                return

            if all(s.track is not track for s in pc.getSenders()):
                pc.addTrack(track)

            if peer.pending_ice:
                buffered_ice = list(peer.pending_ice)
                peer.pending_ice.clear()
                for cand in buffered_ice:
                    try:
                        await pc.addIceCandidate(cand)
                    except Exception as exc:
                        logger.debug("Error flushing buffered ICE candidate: %s", exc)

            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            if self._sessions.get(session_id) is not peer:
                return

            local = pc.localDescription
            if local is None:
                return

            target_bitrate = track.bitrate
            _apply_sender_quality(pc, track)
            if hasattr(track, "encoder_settings"):
                max_br = track.encoder_settings().get("max_bitrate", target_bitrate)
            else:
                max_br = target_bitrate
            answer_sdp = _inject_video_bandwidth_sdp(local.sdp, max(16000, max_br // 1000))

            await self._send_ws(
                {
                    "type": "sdp_answer",
                    "session_id": session_id,
                    "sdp": answer_sdp,
                    "sdp_type": local.type,
                }
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Error handling sdp_offer for session %s: %s", session_id, exc)
            if self._sessions.get(session_id) is peer:
                await self.disconnect_session(reason="sdp_error", session_id=session_id)

    async def _handle_ice_candidate(self, msg: dict[str, Any]) -> None:
        session_id = str(msg.get("session_id") or "")
        peer = self._sessions.get(session_id)
        if peer is None:
            return

        is_valid, candidate = parse_ice_candidate(msg.get("candidate"))
        if not is_valid:
            return

        if peer.pc.remoteDescription is None:
            peer.pending_ice.append(candidate)
            return

        try:
            await peer.pc.addIceCandidate(candidate)
        except Exception as exc:
            logger.debug("Failed to add remote ICE candidate: %s", exc)

    async def _handle_message(self, raw_text: str) -> None:
        try:
            msg = json.loads(raw_text)
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            return

        msg_type = msg.get("type")
        if msg_type == "registered":
            if msg.get("ok"):
                self._emit_status("connected", f"Registered as {self.config.formatted_desk_id}")
        elif msg_type == "incoming_request":
            await self._handle_incoming_request(msg)
        elif msg_type == "sdp_offer":
            await self._handle_sdp_offer(msg)
        elif msg_type == "ice_candidate":
            await self._handle_ice_candidate(msg)
        elif msg_type == "session_ended":
            session_id = str(msg.get("session_id") or "")
            if session_id in self._sessions or session_id in self._pending_consents:
                await self._cleanup_single_session(session_id)
        elif msg_type == "error":
            logger.warning(
                "Signaling error [%s]: %s",
                msg.get("code", "unknown"),
                msg.get("message", ""),
            )

    async def _heartbeat_loop(self, ws: Any) -> None:
        try:
            while not self._stop_event.is_set() and self._ws is ws:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                if self._ws is not ws or self._stop_event.is_set():
                    break
                await self._send_ws({"type": "ping"})
        except asyncio.CancelledError:
            return

    async def run(self) -> None:
        """Connect to signaling server and run host event loop with reconnect backoff."""
        backoff = 1.0
        while not self._stop_event.is_set():
            self._reconnect_requested = False
            server_url = self.config.server_url
            self._emit_status("connecting", server_url)

            await self._ensure_fresh_ice_servers(force=True)

            heartbeat_task: asyncio.Task[None] | None = None
            try:
                async with websockets.connect(server_url) as ws:
                    self._ws = ws
                    backoff = 1.0
                    await self.refresh_registration()
                    heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))

                    async for raw in ws:
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8", errors="replace")
                        try:
                            await self._handle_message(raw)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            logger.exception("Unhandled signaling message error: %s", exc)

            except asyncio.CancelledError:
                raise
            except ConnectionClosed as exc:
                detail = f"Closed ({exc.code})" if exc.code else "Connection closed"
                logger.info("Signaling connection closed: %s", detail)
                self._emit_status("disconnected", detail)
            except Exception as exc:
                logger.warning("Signaling connection error (%s): %s", server_url, exc)
                self._emit_status("disconnected", str(exc))
            finally:
                if heartbeat_task is not None and not heartbeat_task.done():
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass
                self._ws = None
                await self._cleanup_all_sessions()

            if self._stop_event.is_set():
                break

            if self._reconnect_requested:
                continue

            self._emit_status("disconnected", f"Reconnecting in {int(backoff)}s...")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                break
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2.0, 15.0)

        self._emit_status("disconnected", "Stopped")
