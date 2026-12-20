"""Static validation tests for VPS deployment, Docker, Caddy, Coturn, and Git hygiene files."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

REQUIRED_FILES = [
    "Dockerfile",
    ".dockerignore",
    ".gitignore",
    ".gitattributes",
    "deploy/docker-compose.yml",
    "deploy/docker-compose.tunnel.yml",
    "deploy/Caddyfile",
    "deploy/coturn-entrypoint.sh",
    "deploy/install-vps.sh",
    "deploy/.env.vps.example",
]


def test_required_deploy_files_exist() -> None:
    for rel_path in REQUIRED_FILES:
        full_path = ROOT / rel_path
        assert full_path.is_file(), f"Missing required file: {rel_path}"


def test_shell_and_deploy_files_use_lf_line_endings() -> None:
    lf_files = [
        "deploy/coturn-entrypoint.sh",
        "deploy/install-vps.sh",
        "Dockerfile",
        "deploy/Caddyfile",
        "deploy/docker-compose.yml",
        "deploy/docker-compose.tunnel.yml",
        ".gitattributes",
    ]
    for rel_path in lf_files:
        raw = (ROOT / rel_path).read_bytes()
        assert b"\r\n" not in raw, f"CRLF detected in {rel_path}; must use LF (\\n)"


def test_coturn_entrypoint_security_and_ssrf_blocklist() -> None:
    content = (ROOT / "deploy/coturn-entrypoint.sh").read_text(encoding="utf-8")
    assert content.startswith("#!/bin/sh\n")
    for flag in (
        "--use-auth-secret",
        "--static-auth-secret=",
        "--no-loopback-peers",
        "--no-multicast-peers",
        "--no-cli",
        "--no-tls",
        "--no-dtls",
        "--listening-port=3478",
        "--fingerprint",
        "change_me_with_openssl_rand_hex_32",
    ):
        assert flag in content, f"Missing expected coturn flag/guard: {flag}"

    for denied in (
        "--denied-peer-ip=0.0.0.0-0.255.255.255",
        "--denied-peer-ip=10.0.0.0-10.255.255.255",
        "--denied-peer-ip=100.64.0.0-100.127.255.255",
        "--denied-peer-ip=127.0.0.0-127.255.255.255",
        "--denied-peer-ip=169.254.0.0-169.254.255.255",
        "--denied-peer-ip=172.16.0.0-172.31.255.255",
        "--denied-peer-ip=192.168.0.0-192.168.255.255",
        "--denied-peer-ip=::1",
        "--denied-peer-ip=fc00::-fdff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
        "--denied-peer-ip=fe80::-febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
    ):
        assert denied in content, f"Missing SSRF denied-peer-ip entry: {denied}"


def test_docker_compose_ports_env_and_isolation() -> None:
    content = (ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8")
    for expected in (
        "webdesk-server",
        "webdesk-caddy",
        "webdesk-coturn",
        "WEBDESK_MAX_SESSIONS_PER_HOST",
        "WEBDESK_TRUSTED_PROXIES",
        "WEBDESK_TURN_URLS",
        "WEBDESK_TURN_SECRET",
        "WEBDESK_TURN_TTL",
        '"80:80"',
        '"443:443"',
        '"443:443/udp"',
        "network_mode: host",
        "coturn-entrypoint.sh",
    ):
        assert expected in content, f"Missing expected docker-compose setting: {expected}"

    # 17890 must only be exposed internally to Caddy, never published directly on host
    assert "17890:17890" not in content
    assert '"17890"' in content


def test_docker_compose_tunnel_bind_and_cf_turn_env() -> None:
    content = (ROOT / "deploy/docker-compose.tunnel.yml").read_text(encoding="utf-8")
    for expected in (
        "webdesk-server",
        '"127.0.0.1:${WEBDESK_LOCAL_PORT:-8098}:17890"',
        "WEBDESK_MAX_SESSIONS_PER_HOST",
        "WEBDESK_TRUSTED_PROXIES",
        "WEBDESK_CF_TURN_KEY_ID",
        "WEBDESK_CF_TURN_API_TOKEN",
        "WEBDESK_TURN_URLS",
        "WEBDESK_TURN_SECRET",
        "WEBDESK_TURN_TTL",
    ):
        assert expected in content, f"Missing expected tunnel compose setting: {expected}"


def test_dockerfile_security_and_slim_deps() -> None:
    content = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in content
    assert "requirements-server.txt" in content
    assert "requirements-host.txt" not in content
    assert "USER webdesk" in content
    assert "HEALTHCHECK" in content
    assert "/api/health" in content
    assert "--proxy-headers" in content


def test_caddyfile_reverse_proxy_and_headers() -> None:
    content = (ROOT / "deploy/Caddyfile").read_text(encoding="utf-8")
    assert "{$WEBDESK_DOMAIN}" in content
    assert "reverse_proxy webdesk:17890" in content
    assert "X-Content-Type-Options" in content
    assert "X-Frame-Options" in content
    assert "Referrer-Policy" in content


def test_gitignore_and_dockerignore_rules() -> None:
    gitignore_lines = [
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    for must_ignore in (".venv/", "dist/", "build/", ".env", "deploy/.env", "__pycache__/"):
        assert must_ignore in gitignore_lines, f".gitignore missing: {must_ignore}"

    for must_not_ignore in (
        "WebDeskHost.spec",
        "assets/",
        "deploy/.env.vps.example",
        ".env.example",
        "scripts/",
        "server/",
        "host_agent/",
        "web/",
        "tests/",
    ):
        assert must_not_ignore not in gitignore_lines, (
            f".gitignore must not ignore: {must_not_ignore}"
        )

    dockerignore_lines = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for item in (".git", ".venv", "host_agent", "tests", ".env", "deploy/.env", "dist", "build"):
        assert item in dockerignore_lines, f".dockerignore missing: {item}"


def test_gitattributes_enforces_lf() -> None:
    content = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    for pattern in ("*.sh text eol=lf", "Dockerfile text eol=lf", "Caddyfile text eol=lf", "*.yml text eol=lf"):
        assert pattern in content, f".gitattributes missing: {pattern}"


def test_install_vps_script_key_steps() -> None:
    content = (ROOT / "deploy/install-vps.sh").read_text(encoding="utf-8")
    for expected in (
        "EUID",
        "get.docker.com",
        "openssl rand -hex 32",
        "chmod 600",
        "chmod +x",
        "ufw allow 80/tcp",
        "ufw allow 443/tcp",
        "ufw allow 443/udp",
        "ufw allow 3478/tcp",
        "ufw allow 3478/udp",
        "TURN_MIN_PORT",
        "TURN_MAX_PORT",
        "up -d --build",
        "webdesk-server",
        "webdesk-caddy",
        "webdesk-coturn",
    ):
        assert expected in content, f"install-vps.sh missing: {expected}"


def test_env_templates_document_turn_and_proxy_vars() -> None:
    vps_env = (ROOT / "deploy/.env.vps.example").read_text(encoding="utf-8")
    for key in (
        "WEBDESK_DOMAIN",
        "PUBLIC_IP",
        "WEBDESK_TURN_SECRET",
        "TURN_MIN_PORT",
        "TURN_MAX_PORT",
        "WEBDESK_MAX_SESSIONS_PER_HOST",
        "WEBDESK_LOCAL_PORT=8098",
        "WEBDESK_CF_TURN_KEY_ID",
        "WEBDESK_CF_TURN_API_TOKEN",
    ):
        assert key in vps_env

    root_env = (ROOT / ".env.example").read_text(encoding="utf-8")
    for key in (
        "WEBDESK_TURN_URLS",
        "WEBDESK_TURN_SECRET",
        "WEBDESK_TURN_TTL",
        "WEBDESK_TRUSTED_PROXIES",
        "WEBDESK_LOCAL_PORT=8098",
        "WEBDESK_CF_TURN_KEY_ID",
        "WEBDESK_CF_TURN_API_TOKEN",
    ):
        assert key in root_env
