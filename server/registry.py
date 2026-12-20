"""In-memory host and session registry for WebDesk signaling."""

from __future__ import annotations

import re
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Callable

_DESK_ID_STRIP_RE = re.compile(r"[\s-]+")
_DESK_ID_VALID_RE = re.compile(r"^[0-9]{9}$")


def normalize_desk_id(raw: str) -> str | None:
    """Normalize a 9-digit Desk ID by stripping whitespace and hyphens."""
    if not isinstance(raw, str):
        return None
    cleaned = _DESK_ID_STRIP_RE.sub("", raw)
    if _DESK_ID_VALID_RE.fullmatch(cleaned):
        return cleaned
    return None


class RegistryError(Exception):
    """Domain error raised by Registry operations with an error code for signaling."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class HostEntry:
    """Registered online host agent."""

    desk_id: str
    websocket: Any
    hostname: str
    has_password: bool
    connected_at: float
    session_ids: set[str] = field(default_factory=set)

    @property
    def active_session_id(self) -> str | None:
        return next(iter(self.session_ids), None)


@dataclass
class SessionEntry:
    """Active or pending remote desktop signaling session."""

    session_id: str
    desk_id: str
    viewer_ws: Any
    host_ws: Any
    viewer_name: str
    viewer_ip: str
    status: str  # "pending" | "active"
    created_at: float

    def other_peer(self, websocket: Any) -> Any | None:
        """Return the peer websocket for the given participant websocket."""
        if websocket is self.viewer_ws:
            return self.host_ws
        if websocket is self.host_ws:
            return self.viewer_ws
        return None


class Registry:
    """Tracks online hosts, active/pending sessions, and per-IP rate limits."""

    def __init__(
        self,
        *,
        rate_limit_max: int = 10,
        rate_limit_window: float = 60.0,
        max_sessions_per_host: int = 4,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.rate_limit_max = rate_limit_max
        self.rate_limit_window = rate_limit_window
        self.max_sessions_per_host = max(1, int(max_sessions_per_host))
        self._clock = clock

        self._hosts: dict[str, HostEntry] = {}
        self._ws_to_desk: dict[Any, str] = {}
        self._sessions: dict[str, SessionEntry] = {}
        self._ws_to_session: dict[Any, str] = {}
        self._failed_attempts: dict[str, deque[float]] = defaultdict(deque)

    @property
    def hosts_online(self) -> int:
        return len(self._hosts)

    @property
    def active_session_count(self) -> int:
        return sum(1 for sess in self._sessions.values() if sess.status == "active")

    @property
    def total_session_count(self) -> int:
        return len(self._sessions)

    def get_host(self, desk_id: str) -> HostEntry | None:
        normalized = normalize_desk_id(desk_id)
        if normalized is None:
            return None
        return self._hosts.get(normalized)

    def get_host_by_ws(self, websocket: Any) -> HostEntry | None:
        desk_id = self._ws_to_desk.get(websocket)
        if desk_id is None:
            return None
        return self._hosts.get(desk_id)

    def get_session(self, session_id: str) -> SessionEntry | None:
        return self._sessions.get(session_id)

    def get_session_by_ws(self, websocket: Any) -> SessionEntry | None:
        session_id = self._ws_to_session.get(websocket)
        if session_id is not None:
            return self._sessions.get(session_id)
        host = self.get_host_by_ws(websocket)
        if host is not None:
            for sid in host.session_ids:
                session = self._sessions.get(sid)
                if session is not None:
                    return session
        return None

    def _prune_attempts(self, ip: str, now: float) -> deque[float]:
        dq = self._failed_attempts.get(ip)
        if dq is None:
            return deque()
        cutoff = now - self.rate_limit_window
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if not dq:
            self._failed_attempts.pop(ip, None)
            return deque()
        return dq

    def is_rate_limited(self, ip: str) -> bool:
        """Check whether an IP has reached the failed-attempt limit in the active window."""
        if self.rate_limit_max <= 0:
            return False
        key = ip or "unknown"
        now = self._clock()
        dq = self._prune_attempts(key, now)
        return len(dq) >= self.rate_limit_max

    def record_failed_attempt(self, ip: str) -> int:
        """Record a failed/invalid/rejected connection attempt for an IP."""
        key = ip or "unknown"
        now = self._clock()
        dq = self._prune_attempts(key, now)
        dq.append(now)
        self._failed_attempts[key] = dq
        return len(dq)

    def register_host_with_notifications(
        self,
        desk_id: str,
        websocket: Any,
        hostname: str = "",
        has_password: bool = False,
    ) -> tuple[HostEntry, Any | None, list[tuple[Any, str, str]]]:
        """Atomically register or supersede a host and return cleanup notifications.

        Returns (host_entry, replaced_ws, notifications). All detaches of the
        previous desk binding and any superseded host sessions occur
        synchronously in a single step so concurrent registrations cannot race.
        """
        normalized = normalize_desk_id(desk_id)
        if normalized is None:
            raise RegistryError("invalid_id", "Desk ID must be a 9-digit number")

        notifications: list[tuple[Any, str, str]] = []

        # If this websocket was previously registered under a different desk_id, detach it.
        prev_desk = self._ws_to_desk.get(websocket)
        if prev_desk is not None and prev_desk != normalized:
            notifications.extend(self.disconnect_websocket(websocket))

        replaced_ws: Any | None = None
        existing = self._hosts.get(normalized)
        if existing is not None:
            if existing.websocket is websocket:
                existing.hostname = hostname
                existing.has_password = bool(has_password)
                return existing, None, notifications

            replaced_ws = existing.websocket
            for sid in list(existing.session_ids):
                ended = self.end_session(sid)
                if ended is not None:
                    notifications.append((ended.viewer_ws, ended.session_id, "host_replaced"))
            self._ws_to_desk.pop(replaced_ws, None)
            self._hosts.pop(normalized, None)

        entry = HostEntry(
            desk_id=normalized,
            websocket=websocket,
            hostname=hostname,
            has_password=bool(has_password),
            connected_at=time.time(),
        )
        self._hosts[normalized] = entry
        self._ws_to_desk[websocket] = normalized
        return entry, replaced_ws, notifications

    def register_host(
        self,
        desk_id: str,
        websocket: Any,
        hostname: str = "",
        has_password: bool = False,
    ) -> tuple[HostEntry, Any | None]:
        """Register or supersede a host for a 9-digit Desk ID.

        Returns (host_entry, replaced_ws). If an existing different websocket
        held the same desk_id, it is detached (along with any stale sessions)
        and returned as replaced_ws so the server can close it cleanly.
        """
        entry, replaced_ws, _notifications = self.register_host_with_notifications(
            desk_id,
            websocket,
            hostname=hostname,
            has_password=has_password,
        )
        return entry, replaced_ws

    def create_session(
        self,
        desk_id: str,
        viewer_ws: Any,
        viewer_name: str = "Viewer",
        viewer_ip: str = "unknown",
    ) -> SessionEntry:
        """Validate target host and create a pending signaling session."""
        if self.is_rate_limited(viewer_ip):
            raise RegistryError(
                "rate_limited",
                "Too many failed connection attempts. Please wait and try again.",
            )

        if viewer_ws in self._ws_to_session:
            raise RegistryError(
                "viewer_busy",
                "This viewer already has an active or pending session",
            )

        normalized = normalize_desk_id(desk_id)
        if normalized is None:
            self.record_failed_attempt(viewer_ip)
            raise RegistryError("invalid_id", "Desk ID must be a 9-digit number")

        host = self._hosts.get(normalized)
        if host is None:
            self.record_failed_attempt(viewer_ip)
            raise RegistryError("host_not_found", "Target Desk ID is offline or not found")

        if host.websocket is viewer_ws:
            raise RegistryError("invalid_target", "Host cannot connect to itself")

        if len(host.session_ids) >= self.max_sessions_per_host:
            raise RegistryError("host_busy", "Target host has reached maximum concurrent sessions")

        session = SessionEntry(
            session_id=uuid.uuid4().hex,
            desk_id=normalized,
            viewer_ws=viewer_ws,
            host_ws=host.websocket,
            viewer_name=viewer_name or "Viewer",
            viewer_ip=viewer_ip or "unknown",
            status="pending",
            created_at=time.time(),
        )
        self._sessions[session.session_id] = session
        self._ws_to_session[viewer_ws] = session.session_id
        host.session_ids.add(session.session_id)
        return session

    def accept_session(self, session_id: str, host_ws: Any) -> SessionEntry:
        """Transition a pending session to active after host approval."""
        session = self._sessions.get(session_id)
        if session is None:
            raise RegistryError("session_not_found", "Session does not exist or has expired")
        if session.host_ws is not host_ws:
            raise RegistryError("unauthorized", "Only the target host can accept this session")
        if session.status != "pending":
            raise RegistryError("invalid_state", "Session is not awaiting approval")
        session.status = "active"
        return session

    def reject_session(self, session_id: str, host_ws: Any) -> SessionEntry:
        """Reject and remove a pending session after host denial."""
        session = self._sessions.get(session_id)
        if session is None:
            raise RegistryError("session_not_found", "Session does not exist or has expired")
        if session.host_ws is not host_ws:
            raise RegistryError("unauthorized", "Only the target host can reject this session")
        if session.status != "pending":
            raise RegistryError("invalid_state", "Session is not awaiting approval")
        removed = self.end_session(session_id)
        assert removed is not None
        return removed

    def end_session(self, session_id: str) -> SessionEntry | None:
        """Remove a session and clear participant/host references."""
        session = self._sessions.pop(session_id, None)
        if session is None:
            return None

        if self._ws_to_session.get(session.viewer_ws) == session_id:
            self._ws_to_session.pop(session.viewer_ws, None)

        host = self._hosts.get(session.desk_id)
        if host is not None:
            host.session_ids.discard(session_id)

        return session

    def disconnect_websocket(self, websocket: Any) -> list[tuple[Any, str, str]]:
        """Clean up host and session entries associated with a disconnected websocket.

        Returns a list of (peer_ws, session_id, reason) tuples to notify.
        """
        notifications: list[tuple[Any, str, str]] = []

        session_id = self._ws_to_session.get(websocket)
        if session_id is not None:
            ended = self.end_session(session_id)
            if ended is not None:
                peer_ws = ended.other_peer(websocket)
                if peer_ws is not None and peer_ws is not websocket:
                    notifications.append((peer_ws, ended.session_id, "peer_disconnected"))

        desk_id = self._ws_to_desk.pop(websocket, None)
        if desk_id is not None:
            host = self._hosts.get(desk_id)
            if host is not None and host.websocket is websocket:
                for sid in list(host.session_ids):
                    ended = self.end_session(sid)
                    if ended is not None:
                        peer_ws = ended.other_peer(websocket)
                        if peer_ws is not None and peer_ws is not websocket:
                            notifications.append((peer_ws, ended.session_id, "peer_disconnected"))
                self._hosts.pop(desk_id, None)

        return notifications
