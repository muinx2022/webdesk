"""Configuration management and persistent 9-digit Desk ID for WebDesk Host."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_PORT = 17890
DEFAULT_SERVER_URL = f"ws://localhost:{DEFAULT_PORT}/ws"
DEFAULT_EMBEDDED_SERVER_PORT = DEFAULT_PORT
PBKDF2_ITERATIONS = 100_000
_SALT_BYTES = 16
_DESK_ID_STRIP_RE = re.compile(r"[\s-]+")
_DESK_ID_VALID_RE = re.compile(r"^[0-9]{9}$")
_TOKEN_SECRET_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ALIAS_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_ALIAS_WS_RE = re.compile(r"\s+")
MAX_ALIAS_LENGTH = 64


def _sanitize_alias(raw: Any) -> str:
    """Strip control characters, collapse whitespace, and clamp alias to 64 chars."""
    text = _ALIAS_CTRL_RE.sub("", str(raw or ""))
    text = _ALIAS_WS_RE.sub(" ", text).strip()
    return text[:MAX_ALIAS_LENGTH].strip()


def _is_valid_token_secret(raw: str) -> bool:
    """Return True if raw is a valid 64-character hex string (32 bytes)."""
    if not isinstance(raw, str) or not _TOKEN_SECRET_RE.fullmatch(raw):
        return False
    try:
        bytes.fromhex(raw)
    except ValueError:
        return False
    return True


def default_config_path() -> Path:
    """Return the default host configuration path for the current OS."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "WebDesk" / "host_config.json"
    return Path.home() / ".webdesk" / "host_config.json"


def default_transfers_dir() -> Path:
    """Return the default directory for received remote file transfers."""
    return Path.home() / "Downloads" / "WebDesk"


def generate_desk_id() -> str:
    """Generate a cryptographically random 9-digit numeric Desk ID (100000000..999999999)."""
    return str(100_000_000 + secrets.randbelow(900_000_000))


def normalize_desk_id(raw: str) -> str | None:
    """Strip spaces/hyphens and validate a 9-digit ASCII numeric Desk ID."""
    if not isinstance(raw, str):
        return None
    cleaned = _DESK_ID_STRIP_RE.sub("", raw)
    if _DESK_ID_VALID_RE.fullmatch(cleaned):
        return cleaned
    return None


def format_desk_id(desk_id: str) -> str:
    """Format a 9-digit Desk ID as 'XXX XXX XXX' (e.g. '482915307' -> '482 915 307')."""
    normalized = normalize_desk_id(str(desk_id))
    if normalized is None:
        raise ValueError(f"Desk ID must be a 9-digit number, got {desk_id!r}")
    return f"{normalized[:3]} {normalized[3:6]} {normalized[6:]}"


def _derive_password_hash(plain: str, salt: bytes) -> str:
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        plain.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
    )
    return digest.hex()


class HostConfig:
    """Persistent configuration for the WebDesk Host Agent."""

    def __init__(
        self,
        config_path: Path | str | None = None,
        *,
        auto_load: bool = True,
        desk_id: str | None = None,
        device_alias: str = "",
        server_url: str = DEFAULT_SERVER_URL,
        password_enabled: bool = False,
        password_salt: str = "",
        password_hash: str = "",
        token_secret: str = "",
        embedded_server_enabled: bool = True,
        embedded_server_port: int = DEFAULT_EMBEDDED_SERVER_PORT,
        file_transfer_enabled: bool = True,
    ) -> None:
        self.config_path = Path(config_path) if config_path is not None else default_config_path()
        self.desk_id = normalize_desk_id(desk_id) if desk_id is not None else generate_desk_id()
        if self.desk_id is None:
            raise ValueError(f"Invalid desk_id: {desk_id!r}")
        self.device_alias = _sanitize_alias(device_alias)
        self.server_url = server_url or DEFAULT_SERVER_URL
        self.password_enabled = bool(password_enabled)
        self.password_salt = str(password_salt or "")
        self.password_hash = str(password_hash or "")
        self.token_secret = str(token_secret or "")
        if (
            self.password_enabled
            and self.password_salt
            and self.password_hash
            and not _is_valid_token_secret(self.token_secret)
        ):
            self.token_secret = secrets.token_hex(32)
        self.embedded_server_enabled = bool(embedded_server_enabled)
        self.embedded_server_port = self._sanitize_port(embedded_server_port)
        self.file_transfer_enabled = bool(file_transfer_enabled)

        if auto_load:
            self._load_or_initialize()

    @staticmethod
    def _sanitize_port(raw_port: Any) -> int:
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            return DEFAULT_EMBEDDED_SERVER_PORT
        if 1 <= port <= 65535:
            return port
        return DEFAULT_EMBEDDED_SERVER_PORT

    @classmethod
    def load(cls, config_path: Path | str | None = None) -> HostConfig:
        """Load configuration from disk, initializing a persistent Desk ID if missing."""
        return cls(config_path=config_path, auto_load=True)

    @property
    def formatted_desk_id(self) -> str:
        """Return the Desk ID formatted as 'XXX XXX XXX'."""
        return format_desk_id(self.desk_id)

    @property
    def effective_hostname(self) -> str:
        """Return the custom device alias if configured, otherwise the OS hostname."""
        return self.device_alias or (socket.gethostname() or "").strip()[:MAX_ALIAS_LENGTH] or "Host"

    def _load_or_initialize(self) -> None:
        if not self.config_path.exists():
            self.save()
            return

        try:
            raw_text = self.config_path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to parse host config %s (%s); regenerating defaults", self.config_path, exc)
            self.desk_id = generate_desk_id()
            self.save()
            return

        if not isinstance(data, dict):
            logger.warning("Invalid host config structure in %s; regenerating defaults", self.config_path)
            self.desk_id = generate_desk_id()
            self.save()
            return

        loaded_id = normalize_desk_id(str(data.get("desk_id", "")))
        dirty = False
        if loaded_id is not None:
            self.desk_id = loaded_id
        else:
            self.desk_id = generate_desk_id()
            dirty = True

        raw_server = data.get("server_url")
        if isinstance(raw_server, str) and raw_server.strip():
            self.server_url = raw_server.strip()
        else:
            self.server_url = DEFAULT_SERVER_URL

        self.password_enabled = bool(data.get("password_enabled", False))
        self.password_salt = str(data.get("password_salt") or "")
        self.password_hash = str(data.get("password_hash") or "")

        if self.password_enabled and (not self.password_salt or not self.password_hash):
            self.password_enabled = False
            self.password_salt = ""
            self.password_hash = ""
            dirty = True

        self.token_secret = str(data.get("token_secret") or "")
        if self.password_enabled:
            if not _is_valid_token_secret(self.token_secret):
                self.token_secret = secrets.token_hex(32)
                dirty = True
        elif self.token_secret:
            self.token_secret = ""
            dirty = True

        self.device_alias = _sanitize_alias(data.get("device_alias", ""))
        self.embedded_server_enabled = bool(data.get("embedded_server_enabled", True))
        self.embedded_server_port = self._sanitize_port(
            data.get("embedded_server_port", DEFAULT_EMBEDDED_SERVER_PORT)
        )
        self.file_transfer_enabled = bool(data.get("file_transfer_enabled", True))

        if dirty:
            self.save()

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration fields to a JSON-safe dictionary."""
        return {
            "desk_id": self.desk_id,
            "device_alias": self.device_alias,
            "server_url": self.server_url,
            "password_enabled": self.password_enabled,
            "password_salt": self.password_salt,
            "password_hash": self.password_hash,
            "token_secret": self.token_secret,
            "embedded_server_enabled": self.embedded_server_enabled,
            "embedded_server_port": self.embedded_server_port,
            "file_transfer_enabled": self.file_transfer_enabled,
        }

    def save(self, path: Path | str | None = None) -> Path:
        """Persist configuration atomically to disk."""
        target = Path(path) if path is not None else self.config_path
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2) + "\n"
        tmp_target = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
        tmp_target.write_text(payload, encoding="utf-8")
        os.replace(tmp_target, target)
        self.config_path = target
        return target

    def set_password(self, plain: str) -> None:
        """Hash and enable an unattended-access password using salted PBKDF2-HMAC-SHA256."""
        if not isinstance(plain, str) or not plain:
            raise ValueError("Password must be a non-empty string")
        salt = secrets.token_bytes(_SALT_BYTES)
        self.password_salt = salt.hex()
        self.password_hash = _derive_password_hash(plain, salt)
        self.token_secret = secrets.token_hex(32)
        self.password_enabled = True

    def clear_password(self) -> None:
        """Disable and erase the stored unattended-access password."""
        self.password_enabled = False
        self.password_salt = ""
        self.password_hash = ""
        self.token_secret = ""

    def issue_auth_token(self) -> str | None:
        """Issue an HMAC-SHA256 unattended auth token bound to desk_id, password_hash, and secret."""
        if not self.password_enabled or not self.password_salt or not self.password_hash:
            return None
        if not _is_valid_token_secret(self.token_secret):
            self.token_secret = secrets.token_hex(32)
        msg = f"webdesk-unattended-v1:{self.desk_id}:{self.password_hash}".encode("utf-8")
        return hmac.new(bytes.fromhex(self.token_secret), msg, hashlib.sha256).hexdigest()

    def verify_auth_token(self, token: str) -> bool:
        """Constant-time verification of a remembered unattended auth token."""
        if (
            not self.password_enabled
            or not self.password_salt
            or not self.password_hash
            or not _is_valid_token_secret(self.token_secret)
        ):
            return False
        if not isinstance(token, str):
            return False
        cleaned = token.strip().lower()
        if len(cleaned) != 64:
            return False
        msg = f"webdesk-unattended-v1:{self.desk_id}:{self.password_hash}".encode("utf-8")
        expected = hmac.new(bytes.fromhex(self.token_secret), msg, hashlib.sha256).hexdigest()
        return hmac.compare_digest(cleaned, expected)

    def verify_password(self, plain: str) -> bool:
        """Constant-time verification of a plaintext password against the stored PBKDF2 hash."""
        if not self.password_enabled or not self.password_salt or not self.password_hash:
            return False
        if not isinstance(plain, str) or not plain:
            return False
        try:
            salt = bytes.fromhex(self.password_salt)
        except ValueError:
            return False
        candidate_hash = _derive_password_hash(plain, salt)
        return hmac.compare_digest(candidate_hash, self.password_hash)
