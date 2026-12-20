"""Unit tests for server.config and server.registry."""

from __future__ import annotations

import base64
import hashlib
import hmac
from pathlib import Path

import pytest

from server.config import (
    DEFAULT_ICE_SERVERS,
    DEFAULT_TRUSTED_PROXIES,
    Settings,
    build_ice_servers,
    load_settings,
    parse_ice_servers,
    parse_trusted_proxies,
    parse_turn_urls,
)
from server.registry import Registry, RegistryError, normalize_desk_id


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class DummyWS:
    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"DummyWS({self.name!r})"


class TestNormalizeDeskId:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("482915307", "482915307"),
            ("482 915 307", "482915307"),
            ("482-915-307", "482915307"),
            ("  482 - 915\t307\n", "482915307"),
            ("000000000", "000000000"),
        ],
    )
    def test_valid_ids(self, raw: str, expected: str) -> None:
        assert normalize_desk_id(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "12345678",
            "1234567890",
            "482-915-30a",
            "abcdefghi",
            "٤٨٢٩١٥٣٠٧",
            None,
            482915307,
        ],
    )
    def test_invalid_ids(self, raw) -> None:
        assert normalize_desk_id(raw) is None


class TestConfig:
    def test_parse_ice_servers_valid_turn_and_stun(self) -> None:
        raw = (
            '[{"urls":"stun:stun.l.google.com:19302"},'
            '{"urls":["turn:turn.example.com:3478"],'
            '"username":"u","credential":"p"}]'
        )
        parsed = parse_ice_servers(raw)
        assert len(parsed) == 2
        assert parsed[1]["username"] == "u"

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            "",
            "   ",
            "{not-json",
            "{}",
            "[]",
            '[{"no_urls": true}]',
            '[{"urls": ""}]',
            '[{"urls": [""]}]',
            '[{"urls": 123}]',
        ],
    )
    def test_parse_ice_servers_fallback(self, raw: str | None) -> None:
        assert parse_ice_servers(raw) == DEFAULT_ICE_SERVERS

    def test_load_settings_from_dotenv_and_env_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "# comment",
                    "WEBDESK_HOST=127.0.0.1",
                    "WEBDESK_PORT=9001",
                    "WEBDESK_CONSENT_TIMEOUT=15",
                    "WEBDESK_RATE_LIMIT_MAX=4",
                    "WEBDESK_RATE_LIMIT_WINDOW=120",
                    "WEBDESK_MAX_SESSIONS_PER_HOST=6",
                    'WEBDESK_ICE_SERVERS=[{"urls":"stun:custom.stun:3478"}]',
                ]
            ),
            encoding="utf-8",
        )
        for key in (
            "WEBDESK_HOST",
            "WEBDESK_PORT",
            "WEBDESK_CONSENT_TIMEOUT",
            "WEBDESK_RATE_LIMIT_MAX",
            "WEBDESK_RATE_LIMIT_WINDOW",
            "WEBDESK_MAX_SESSIONS_PER_HOST",
            "WEBDESK_ICE_SERVERS",
        ):
            monkeypatch.delenv(key, raising=False)

        settings = load_settings(env_file=env_file)
        assert settings.host == "127.0.0.1"
        assert settings.port == 9001
        assert settings.consent_timeout == 15.0
        assert settings.rate_limit_max == 4
        assert settings.rate_limit_window == 120.0
        assert settings.max_sessions_per_host == 6
        assert settings.ice_servers == [{"urls": "stun:custom.stun:3478"}]

        # OS environment overrides .env
        monkeypatch.setenv("WEBDESK_PORT", "7777")
        monkeypatch.setenv("WEBDESK_MAX_SESSIONS_PER_HOST", "2")
        settings2 = load_settings(env_file=env_file)
        assert settings2.port == 7777
        assert settings2.max_sessions_per_host == 2

        # Below-minimum / invalid value falls back to default 4
        monkeypatch.setenv("WEBDESK_MAX_SESSIONS_PER_HOST", "0")
        assert load_settings(env_file=env_file).max_sessions_per_host == 4

    def test_parse_turn_urls_trusted_proxies_and_build_ice_servers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert parse_turn_urls(None) == []
        assert parse_turn_urls("") == []
        assert parse_turn_urls(
            '["turn:desk.example.com:3478?transport=udp","stun:ignore.me:3478","TURNS:desk.example.com:5349"]'
        ) == [
            "turn:desk.example.com:3478?transport=udp",
            "TURNS:desk.example.com:5349",
        ]
        assert parse_turn_urls(
            "turn:a.example.com:3478?transport=udp, turns:a.example.com:5349, http://bad"
        ) == [
            "turn:a.example.com:3478?transport=udp",
            "turns:a.example.com:5349",
        ]

        assert parse_trusted_proxies(None) == DEFAULT_TRUSTED_PROXIES
        assert parse_trusted_proxies("bad-cidr,also-bad") == DEFAULT_TRUSTED_PROXIES
        assert parse_trusted_proxies("127.0.0.1, 172.18.0.0/16, bad, *") == (
            "127.0.0.1",
            "172.18.0.0/16",
            "*",
        )

        settings = Settings(
            ice_servers=[{"urls": "stun:stun.example.com:3478"}],
            turn_urls=["turn:desk.example.com:3478?transport=udp"],
            turn_secret="my-shared-coturn-secret",
            turn_ttl=3600,
        )
        built = build_ice_servers(settings, now=1_700_000_000)
        assert len(built) == 2
        assert built[0] == {"urls": "stun:stun.example.com:3478"}
        turn_entry = built[1]
        assert turn_entry["urls"] == ["turn:desk.example.com:3478?transport=udp"]
        assert turn_entry["username"] == "1700003600:webdesk"
        expected_cred = base64.b64encode(
            hmac.new(
                b"my-shared-coturn-secret",
                b"1700003600:webdesk",
                hashlib.sha1,
            ).digest()
        ).decode("ascii")
        assert turn_entry["credential"] == expected_cred

        # load_settings picks up TURN and trusted proxy settings from .env
        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "WEBDESK_TURN_URLS=turn:vps.example.com:3478?transport=udp,turns:vps.example.com:5349",
                    "WEBDESK_TURN_SECRET=env-secret",
                    "WEBDESK_TURN_TTL=7200",
                    "WEBDESK_TRUSTED_PROXIES=127.0.0.1,172.18.0.0/16",
                ]
            ),
            encoding="utf-8",
        )
        for key in (
            "WEBDESK_TURN_URLS",
            "WEBDESK_TURN_SECRET",
            "WEBDESK_TURN_TTL",
            "WEBDESK_TRUSTED_PROXIES",
        ):
            monkeypatch.delenv(key, raising=False)
        loaded = load_settings(env_file=env_file)
        assert loaded.turn_urls == [
            "turn:vps.example.com:3478?transport=udp",
            "turns:vps.example.com:5349",
        ]
        assert loaded.turn_secret == "env-secret"
        assert loaded.turn_ttl == 7200
        assert loaded.trusted_proxies == ("127.0.0.1", "172.18.0.0/16")


class TestRegistry:
    def test_register_and_supersede_host(self) -> None:
        reg = Registry()
        ws1 = DummyWS("host1")
        ws2 = DummyWS("host2")
        viewer = DummyWS("viewer")

        entry1, replaced1 = reg.register_host("482 915 307", ws1, "PC-1", False)
        assert entry1.desk_id == "482915307"
        assert replaced1 is None
        assert reg.hosts_online == 1

        # Re-register same ws updates metadata without replacing
        entry1_updated, replaced_same = reg.register_host("482915307", ws1, "PC-1B", True)
        assert replaced_same is None
        assert entry1_updated.hostname == "PC-1B"
        assert entry1_updated.has_password is True

        # Start a session on ws1, then supersede with ws2 -> cleans up stale session
        session = reg.create_session("482915307", viewer, "Chrome", "10.0.0.2")
        reg.accept_session(session.session_id, ws1)
        assert reg.active_session_count == 1

        entry2, replaced2 = reg.register_host("482-915-307", ws2, "PC-2", False)
        assert replaced2 is ws1
        assert entry2.websocket is ws2
        assert reg.hosts_online == 1
        assert reg.active_session_count == 0
        assert reg.total_session_count == 0
        assert reg.get_host_by_ws(ws1) is None

    def test_register_invalid_id(self) -> None:
        reg = Registry()
        with pytest.raises(RegistryError) as exc_info:
            reg.register_host("12345", DummyWS("h"), "PC", False)
        assert exc_info.value.code == "invalid_id"

    def test_session_lifecycle_accept_and_end(self) -> None:
        reg = Registry(max_sessions_per_host=1)
        host_ws = DummyWS("host")
        viewer_ws = DummyWS("viewer")
        reg.register_host("482915307", host_ws, "PC", False)

        session = reg.create_session("482 915 307", viewer_ws, "Edge", "192.168.1.50")
        assert session.status == "pending"
        assert reg.active_session_count == 0
        assert reg.total_session_count == 1
        assert reg.get_host("482915307").active_session_id == session.session_id
        assert reg.get_session_by_ws(viewer_ws) is session
        assert reg.get_session_by_ws(host_ws) is session

        # Second viewer gets host_busy while pending when limit is 1
        with pytest.raises(RegistryError) as busy_exc:
            reg.create_session("482915307", DummyWS("viewer2"), "V2", "192.168.1.51")
        assert busy_exc.value.code == "host_busy"

        # Unauthorized ws cannot accept
        with pytest.raises(RegistryError) as unauth_exc:
            reg.accept_session(session.session_id, viewer_ws)
        assert unauth_exc.value.code == "unauthorized"

        accepted = reg.accept_session(session.session_id, host_ws)
        assert accepted.status == "active"
        assert reg.active_session_count == 1

        # Cannot accept twice
        with pytest.raises(RegistryError) as state_exc:
            reg.accept_session(session.session_id, host_ws)
        assert state_exc.value.code == "invalid_state"

        ended = reg.end_session(session.session_id)
        assert ended is accepted
        assert reg.active_session_count == 0
        assert reg.total_session_count == 0
        assert reg.get_host("482915307").active_session_id is None
        assert reg.get_session_by_ws(viewer_ws) is None
        assert reg.get_session_by_ws(host_ws) is None
        assert reg.end_session(session.session_id) is None

    def test_multi_session_default_limit_and_slot_release(self) -> None:
        reg = Registry()
        assert reg.max_sessions_per_host == 4
        host_ws = DummyWS("host")
        reg.register_host("482915307", host_ws, "PC", False)

        viewers = [DummyWS(f"v{i}") for i in range(5)]
        sessions = []
        for idx in range(4):
            sess = reg.create_session("482915307", viewers[idx], f"V{idx}", f"10.0.0.{idx + 1}")
            reg.accept_session(sess.session_id, host_ws)
            sessions.append(sess)

        assert reg.active_session_count == 4
        assert reg.total_session_count == 4
        assert reg.get_host("482915307").session_ids == {s.session_id for s in sessions}
        for idx in range(4):
            assert reg.get_session_by_ws(viewers[idx]) is sessions[idx]
        assert reg.get_session_by_ws(host_ws) in sessions

        # 5th viewer hits host_busy
        with pytest.raises(RegistryError) as busy_exc:
            reg.create_session("482915307", viewers[4], "V4", "10.0.0.5")
        assert busy_exc.value.code == "host_busy"

        # Ending one session frees a slot immediately without affecting others
        ended = reg.end_session(sessions[1].session_id)
        assert ended is sessions[1]
        assert reg.active_session_count == 3

        s5 = reg.create_session("482915307", viewers[4], "V4", "10.0.0.5")
        reg.accept_session(s5.session_id, host_ws)
        assert reg.active_session_count == 4

        # Disconnecting one viewer frees a slot and notifies only host for that session
        notes = reg.disconnect_websocket(viewers[0])
        assert notes == [(host_ws, sessions[0].session_id, "peer_disconnected")]
        assert reg.active_session_count == 3
        assert reg.hosts_online == 1

        # Re-connecting freed slot succeeds
        v6 = DummyWS("v6")
        s6 = reg.create_session("482915307", v6, "V6", "10.0.0.6")
        assert s6.status == "pending"
        assert reg.total_session_count == 4

    def test_host_disconnect_and_supersede_clear_all_sessions(self) -> None:
        reg = Registry()
        host1 = DummyWS("host1")
        host2 = DummyWS("host2")
        v_active = DummyWS("v_active")
        v_pending = DummyWS("v_pending")
        reg.register_host("555666777", host1, "PC", False)

        s_active = reg.create_session("555666777", v_active, "ActiveV", "10.0.0.1")
        reg.accept_session(s_active.session_id, host1)
        s_pending = reg.create_session("555666777", v_pending, "PendingV", "10.0.0.2")

        assert reg.active_session_count == 1
        assert reg.total_session_count == 2

        # Host disconnect notifies BOTH active and pending viewers and cleans everything
        notes = reg.disconnect_websocket(host1)
        assert len(notes) == 2
        assert {(ws, sid, reason) for ws, sid, reason in notes} == {
            (v_active, s_active.session_id, "peer_disconnected"),
            (v_pending, s_pending.session_id, "peer_disconnected"),
        }
        assert reg.hosts_online == 0
        assert reg.active_session_count == 0
        assert reg.total_session_count == 0
        assert reg.get_session_by_ws(v_active) is None
        assert reg.get_session_by_ws(v_pending) is None

        # Re-register host1 with active + pending sessions, then supersede with host2
        reg.register_host("555666777", host1, "PC", False)
        s1 = reg.create_session("555666777", v_active, "ActiveV", "10.0.0.1")
        reg.accept_session(s1.session_id, host1)
        s2 = reg.create_session("555666777", v_pending, "PendingV", "10.0.0.2")

        entry2, replaced, replace_notes = reg.register_host_with_notifications(
            "555666777", host2, "PC-New", False
        )
        assert replaced is host1
        assert {(ws, sid, reason) for ws, sid, reason in replace_notes} == {
            (v_active, s1.session_id, "host_replaced"),
            (v_pending, s2.session_id, "host_replaced"),
        }
        assert entry2.websocket is host2
        assert entry2.session_ids == set()
        assert reg.hosts_online == 1
        assert reg.active_session_count == 0
        assert reg.total_session_count == 0
        assert reg.get_session(s1.session_id) is None
        assert reg.get_session(s2.session_id) is None
        assert reg.get_session_by_ws(v_active) is None
        assert reg.get_session_by_ws(v_pending) is None

        # Rebinding same host websocket to a new desk_id returns peer_disconnected
        s3 = reg.create_session("555666777", v_active, "ActiveV", "10.0.0.1")
        entry3, replaced3, rebind_notes = reg.register_host_with_notifications(
            "888999000", host2, "PC-Moved", False
        )
        assert replaced3 is None
        assert entry3.desk_id == "888999000"
        assert rebind_notes == [(v_active, s3.session_id, "peer_disconnected")]
        assert reg.get_host("555666777") is None
        assert reg.hosts_online == 1
        assert reg.total_session_count == 0

    def test_reject_session_releases_host(self) -> None:
        reg = Registry()
        host_ws = DummyWS("host")
        v1 = DummyWS("v1")
        v2 = DummyWS("v2")
        reg.register_host("111222333", host_ws, "PC", True)

        s1 = reg.create_session("111222333", v1, "V1", "10.0.0.1")
        rejected = reg.reject_session(s1.session_id, host_ws)
        assert rejected.session_id == s1.session_id
        assert reg.total_session_count == 0
        assert reg.get_host("111222333").active_session_id is None

        s2 = reg.create_session("111222333", v2, "V2", "10.0.0.2")
        assert s2.desk_id == "111222333"

    def test_disconnect_websocket_cleanup(self) -> None:
        reg = Registry()
        host_ws = DummyWS("host")
        viewer_ws = DummyWS("viewer")
        reg.register_host("555666777", host_ws, "PC", False)

        # Viewer disconnects -> host stays online, host notified
        s1 = reg.create_session("555666777", viewer_ws, "V", "10.0.0.5")
        notes = reg.disconnect_websocket(viewer_ws)
        assert notes == [(host_ws, s1.session_id, "peer_disconnected")]
        assert reg.hosts_online == 1
        assert reg.get_host("555666777").active_session_id is None

        # Host disconnects during active session -> host removed, viewer notified
        v2 = DummyWS("v2")
        s2 = reg.create_session("555666777", v2, "V2", "10.0.0.6")
        reg.accept_session(s2.session_id, host_ws)
        notes2 = reg.disconnect_websocket(host_ws)
        assert notes2 == [(v2, s2.session_id, "peer_disconnected")]
        assert reg.hosts_online == 0
        assert reg.total_session_count == 0

    def test_rate_limit_sliding_window(self) -> None:
        clock = FakeClock(100.0)
        reg = Registry(rate_limit_max=3, rate_limit_window=60.0, clock=clock)
        reg.register_host("999888777", DummyWS("host"), "PC", True)

        # 2 invalid IDs + 1 missing host -> 3 failed attempts for 1.2.3.4
        for bad in ("bad", "123", "000000000"):
            with pytest.raises(RegistryError):
                reg.create_session(bad, DummyWS(bad), "V", "1.2.3.4")

        assert reg.is_rate_limited("1.2.3.4") is True
        assert reg.is_rate_limited("5.6.7.8") is False

        with pytest.raises(RegistryError) as rl_exc:
            reg.create_session("999888777", DummyWS("v"), "V", "1.2.3.4")
        assert rl_exc.value.code == "rate_limited"

        # Different IP still succeeds
        sess = reg.create_session("999888777", DummyWS("v_other"), "V", "5.6.7.8")
        assert sess.desk_id == "999888777"

        # Advance past window -> 1.2.3.4 recovers
        clock.advance(60.1)
        assert reg.is_rate_limited("1.2.3.4") is False
