"""Configuration loader for WebDesk signaling server."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PORT = 17890


def default_web_dir() -> Path:
    """Return the static web directory for both source and frozen PyInstaller builds."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "web"
    return PROJECT_ROOT / "web"
DEFAULT_ICE_SERVERS: list[dict[str, Any]] = [
    {"urls": "stun:stun.l.google.com:19302"}
]
DEFAULT_TURN_TTL = 43200
DEFAULT_TRUSTED_PROXIES: tuple[str, ...] = ("127.0.0.1", "::1", "testclient")


def _default_ice_servers() -> list[dict[str, Any]]:
    return [dict(entry) for entry in DEFAULT_ICE_SERVERS]


def _parse_dotenv_file(env_path: Path) -> dict[str, str]:
    """Parse key=value pairs from a .env file without external dependencies."""
    parsed: dict[str, str] = {}
    if not env_path.is_file():
        return parsed

    try:
        content = env_path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("Failed to read .env file at %s: %s", env_path, exc)
        return parsed

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and (
            (value.startswith('"') and value.endswith('"'))
            or (value.startswith("'") and value.endswith("'"))
        ):
            value = value[1:-1]
        parsed[key] = value

    return parsed


def _parse_int(raw: str | None, default: int, *, minimum: int = 1) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("Invalid integer config value %r; using default %s", raw, default)
        return default
    if value < minimum:
        logger.warning(
            "Integer config value %s below minimum %s; using default %s",
            value,
            minimum,
            default,
        )
        return default
    return value


def _parse_float(raw: str | None, default: float, *, minimum: float = 0.001) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        logger.warning("Invalid float config value %r; using default %s", raw, default)
        return default
    if value < minimum:
        logger.warning(
            "Float config value %s below minimum %s; using default %s",
            value,
            minimum,
            default,
        )
        return default
    return value


def parse_ice_servers(raw: str | None) -> list[dict[str, Any]]:
    """Validate WEBDESK_ICE_SERVERS JSON list with safe STUN fallback."""
    if raw is None or not raw.strip():
        return _default_ice_servers()

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("Invalid WEBDESK_ICE_SERVERS JSON (%s); using default STUN", exc)
        return _default_ice_servers()

    if not isinstance(parsed, list) or not parsed:
        logger.warning("WEBDESK_ICE_SERVERS must be a non-empty JSON list; using default STUN")
        return _default_ice_servers()

    validated: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict) or "urls" not in item:
            logger.warning("Invalid ICE server entry %r; using default STUN", item)
            return _default_ice_servers()
        urls = item["urls"]
        if isinstance(urls, str):
            if not urls.strip():
                logger.warning("Empty ICE urls string; using default STUN")
                return _default_ice_servers()
        elif isinstance(urls, list):
            if not urls or not all(isinstance(u, str) and u.strip() for u in urls):
                logger.warning("Invalid ICE urls list %r; using default STUN", urls)
                return _default_ice_servers()
        else:
            logger.warning("Invalid ICE urls type %r; using default STUN", urls)
            return _default_ice_servers()
        validated.append(dict(item))

    return validated


def parse_turn_urls(raw: str | None) -> list[str]:
    """Parse WEBDESK_TURN_URLS from JSON list or comma-separated string."""
    if raw is None or not raw.strip():
        return []
    text = raw.strip()
    items: list[Any]
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            logger.warning("Invalid WEBDESK_TURN_URLS JSON (%s); ignoring TURN URLs", exc)
            return []
        if not isinstance(parsed, list):
            logger.warning("WEBDESK_TURN_URLS JSON must be a list; ignoring TURN URLs")
            return []
        items = parsed
    else:
        items = text.split(",")

    valid: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        url = item.strip()
        if url and url.lower().startswith(("turn:", "turns:")):
            valid.append(url)
    return valid


def parse_trusted_proxies(raw: str | None) -> tuple[str, ...]:
    """Parse WEBDESK_TRUSTED_PROXIES comma-separated IPs/CIDRs with safe loopback defaults."""
    if raw is None or not raw.strip():
        return DEFAULT_TRUSTED_PROXIES

    valid: list[str] = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        if tok in ("*", "testclient", "localhost"):
            valid.append(tok)
            continue
        try:
            ipaddress.ip_network(tok, strict=False)
        except ValueError:
            logger.warning("Ignoring invalid WEBDESK_TRUSTED_PROXIES entry %r", tok)
            continue
        valid.append(tok)

    return tuple(valid) if valid else DEFAULT_TRUSTED_PROXIES


def build_ice_servers(settings: Settings, *, now: int | None = None) -> list[dict[str, Any]]:
    """Build ICE server list including Coturn ephemeral HMAC-SHA1 TURN credentials if configured."""
    result = [dict(entry) for entry in settings.ice_servers]
    secret = settings.turn_secret.strip()
    if settings.turn_urls and secret:
        ttl = max(60, int(settings.turn_ttl))
        expiry = (int(time.time()) if now is None else int(now)) + ttl
        username = f"{expiry}:webdesk"
        digest = hmac.new(
            secret.encode("utf-8"),
            username.encode("utf-8"),
            hashlib.sha1,
        ).digest()
        credential = base64.b64encode(digest).decode("ascii")
        result.append(
            {
                "urls": list(settings.turn_urls),
                "username": username,
                "credential": credential,
            }
        )
    return result


def fetch_cloudflare_turn_ice_servers(
    key_id: str,
    api_token: str,
    ttl: int = DEFAULT_TURN_TTL,
    *,
    timeout: float = 4.0,
) -> list[dict[str, Any]]:
    """Fetch ephemeral ICE servers from Cloudflare Realtime TURN API (safe fallback to [])."""
    clean_key_id = (key_id or "").strip()
    clean_token = (api_token or "").strip()
    if not clean_key_id or not clean_token:
        return []

    url = (
        f"https://rtc.live.cloudflare.com/v1/turn/keys/"
        f"{clean_key_id}/credentials/generate-ice-servers"
    )
    clamped_ttl = max(60, min(86400, int(ttl)))
    body = json.dumps({"ttl": clamped_ttl}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {clean_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; WebDeskServer/1.0)",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if not (200 <= int(resp.status) < 300):
                logger.warning(
                    "Cloudflare TURN API returned HTTP %s; falling back to base ICE servers",
                    resp.status,
                )
                return []
            payload = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError, RuntimeError) as exc:
        logger.warning("Failed to fetch Cloudflare TURN ICE servers: %s", exc)
        return []

    raw_ice = payload.get("iceServers") if isinstance(payload, dict) else None
    if isinstance(raw_ice, dict) and "urls" in raw_ice:
        raw_ice = [raw_ice]
    if not isinstance(raw_ice, list):
        return []

    return [dict(item) for item in raw_ice if isinstance(item, dict) and item.get("urls")]


@dataclass
class Settings:
    """Runtime settings for the WebDesk signaling server."""

    host: str = "0.0.0.0"
    port: int = DEFAULT_PORT
    consent_timeout: float = 30.0
    rate_limit_max: int = 10
    rate_limit_window: float = 60.0
    max_sessions_per_host: int = 4
    ice_servers: list[dict[str, Any]] = field(default_factory=_default_ice_servers)
    turn_urls: list[str] = field(default_factory=list)
    turn_secret: str = ""
    turn_ttl: int = DEFAULT_TURN_TTL
    cf_turn_key_id: str = ""
    cf_turn_api_token: str = ""
    trusted_proxies: tuple[str, ...] = DEFAULT_TRUSTED_PROXIES
    web_dir: Path = field(default_factory=default_web_dir)


def load_settings(env_file: Path | str | None = None) -> Settings:
    """Load Settings from environment variables with optional .env fallback."""
    dotenv_path = Path(env_file) if env_file is not None else PROJECT_ROOT / ".env"
    dotenv_values = _parse_dotenv_file(dotenv_path)

    def get_var(name: str) -> str | None:
        if name in os.environ:
            return os.environ[name]
        return dotenv_values.get(name)

    host = (get_var("WEBDESK_HOST") or "0.0.0.0").strip() or "0.0.0.0"
    port = _parse_int(get_var("WEBDESK_PORT"), DEFAULT_PORT, minimum=1)
    consent_timeout = _parse_float(get_var("WEBDESK_CONSENT_TIMEOUT"), 30.0, minimum=0.01)
    rate_limit_max = _parse_int(get_var("WEBDESK_RATE_LIMIT_MAX"), 10, minimum=1)
    rate_limit_window = _parse_float(get_var("WEBDESK_RATE_LIMIT_WINDOW"), 60.0, minimum=0.01)
    max_sessions_per_host = _parse_int(get_var("WEBDESK_MAX_SESSIONS_PER_HOST"), 4, minimum=1)
    ice_servers = parse_ice_servers(get_var("WEBDESK_ICE_SERVERS"))
    turn_urls = parse_turn_urls(get_var("WEBDESK_TURN_URLS"))
    turn_secret = (get_var("WEBDESK_TURN_SECRET") or "").strip()
    turn_ttl = _parse_int(get_var("WEBDESK_TURN_TTL"), DEFAULT_TURN_TTL, minimum=60)
    cf_turn_key_id = (get_var("WEBDESK_CF_TURN_KEY_ID") or "").strip()
    cf_turn_api_token = (get_var("WEBDESK_CF_TURN_API_TOKEN") or "").strip()
    trusted_proxies = parse_trusted_proxies(get_var("WEBDESK_TRUSTED_PROXIES"))

    raw_web_dir = get_var("WEBDESK_WEB_DIR")
    web_dir = Path(raw_web_dir) if raw_web_dir else default_web_dir()

    return Settings(
        host=host,
        port=port,
        consent_timeout=consent_timeout,
        rate_limit_max=rate_limit_max,
        rate_limit_window=rate_limit_window,
        max_sessions_per_host=max_sessions_per_host,
        ice_servers=ice_servers,
        turn_urls=turn_urls,
        turn_secret=turn_secret,
        turn_ttl=turn_ttl,
        cf_turn_key_id=cf_turn_key_id,
        cf_turn_api_token=cf_turn_api_token,
        trusted_proxies=trusted_proxies,
        web_dir=web_dir,
    )
