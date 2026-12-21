"""WebSocket signaling integration tests using FastAPI TestClient."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from server.config import Settings
from server.main import create_app


def _make_client(
    tmp_path: Path,
    *,
    consent_timeout: float = 30.0,
    rate_limit_max: int = 10,
    rate_limit_window: float = 60.0,
    max_sessions_per_host: int = 4,
    ice_servers: list[dict] | None = None,
) -> TestClient:
    settings = Settings(
        consent_timeout=consent_timeout,
        rate_limit_max=rate_limit_max,
        rate_limit_window=rate_limit_window,
        max_sessions_per_host=max_sessions_per_host,
        ice_servers=ice_servers or [{"urls": "stun:stun.l.google.com:19302"}],
        web_dir=tmp_path / "nonexistent_web",
    )
    app = create_app(settings)
    return TestClient(app)


def test_http_endpoints_health_and_ice_config(tmp_path: Path) -> None:
    custom_ice = [
        {"urls": "stun:stun.example.com:3478"},
        {"urls": "turn:turn.example.com:3478", "username": "u", "credential": "p"},
    ]
    with _make_client(tmp_path, ice_servers=custom_ice) as client:
        ice_resp = client.get("/api/ice-config")
        assert ice_resp.status_code == 200
        assert ice_resp.json() == {"iceServers": custom_ice}

        health_resp = client.get("/api/health")
        assert health_resp.status_code == 200
        assert health_resp.json() == {
            "status": "ok",
            "hosts_online": 0,
            "active_sessions": 0,
        }

        # Non-existent web_dir returns 404 gracefully rather than raising RuntimeError
        missing_root = client.get("/")
        assert missing_root.status_code == 404


def test_static_web_dir_mounted_after_api_and_ws(tmp_path: Path) -> None:
    web_dir = tmp_path / "web"
    (web_dir / "js").mkdir(parents=True)
    (web_dir / "index.html").write_text("<html><body>WebDesk UI</body></html>", encoding="utf-8")
    (web_dir / "styles.css").write_text("body { margin: 0; }", encoding="utf-8")
    (web_dir / "js" / "app.js").write_text("console.log('webdesk');", encoding="utf-8")

    app = create_app(Settings(web_dir=web_dir))
    with TestClient(app) as client:
        for static_path, expected_text in (
            ("/", "WebDesk UI"),
            ("/index.html", "WebDesk UI"),
            ("/styles.css", "margin: 0"),
            ("/js/app.js", "console.log"),
        ):
            resp = client.get(static_path)
            assert resp.status_code == 200
            assert expected_text in resp.text
            assert "no-store" in resp.headers.get("Cache-Control", "")
            assert resp.headers.get("Cache-Control") == "no-cache, no-store, must-revalidate"
            assert resp.headers.get("Pragma") == "no-cache"

        # API routes and /ws remain untouched and take precedence over static "/" mount
        health_resp = client.get("/api/health")
        assert health_resp.status_code == 200
        assert "Cache-Control" not in health_resp.headers
        assert "Pragma" not in health_resp.headers

        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}


def test_register_host_valid_invalid_and_supersede(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        with client.websocket_connect("/ws") as host1:
            host1.send_json(
                {
                    "type": "register_host",
                    "desk_id": "bad-id",
                    "hostname": "PC1",
                    "has_password": False,
                }
            )
            err = host1.receive_json()
            assert err["type"] == "error"
            assert err["code"] == "invalid_id"

            host1.send_json(
                {
                    "type": "register_host",
                    "desk_id": "482 915 307",
                    "hostname": "PC1",
                    "has_password": False,
                }
            )
            ack1 = host1.receive_json()
            assert ack1 == {"type": "registered", "ok": True, "desk_id": "482915307"}

            assert client.get("/api/health").json()["hosts_online"] == 1

            # New host supersedes old host with same Desk ID -> old closed with 4001
            with client.websocket_connect("/ws") as host2:
                host2.send_json(
                    {
                        "type": "register_host",
                        "desk_id": "482-915-307",
                        "hostname": "PC1-reconnected",
                        "has_password": True,
                    }
                )
                ack2 = host2.receive_json()
                assert ack2 == {"type": "registered", "ok": True, "desk_id": "482915307"}
                assert client.get("/api/health").json()["hosts_online"] == 1

                try:
                    host1.receive_json()
                    raise AssertionError("Expected host1 to be disconnected with 4001")
                except WebSocketDisconnect as exc:
                    assert exc.code == 4001


def test_full_signaling_lifecycle_sdp_ice_and_end_session(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        with client.websocket_connect("/ws") as host, client.websocket_connect("/ws") as viewer:
            host.send_json(
                {
                    "type": "register_host",
                    "desk_id": "482915307",
                    "hostname": "Workstation",
                    "has_password": False,
                }
            )
            assert host.receive_json()["ok"] is True

            viewer.send_json(
                {
                    "type": "connect_request",
                    "desk_id": "482 915 307",
                    "viewer_name": "Chrome",
                    "password": None,
                }
            )
            pending = viewer.receive_json()
            assert pending["type"] == "request_pending"
            assert pending["desk_id"] == "482915307"
            session_id = pending["session_id"]

            incoming = host.receive_json()
            assert incoming["type"] == "incoming_request"
            assert incoming["session_id"] == session_id
            assert incoming["viewer_name"] == "Chrome"
            assert incoming["password"] is None

            # Relay is blocked before session is accepted
            viewer.send_json(
                {
                    "type": "sdp_offer",
                    "session_id": session_id,
                    "sdp": "v=0...",
                    "sdp_type": "offer",
                }
            )
            early_err = viewer.receive_json()
            assert early_err["type"] == "error"
            assert early_err["code"] == "session_not_active"

            # Host accepts
            host.send_json(
                {
                    "type": "connect_response",
                    "session_id": session_id,
                    "accepted": True,
                    "reason": "",
                }
            )
            accepted_msg = viewer.receive_json()
            assert accepted_msg == {
                "type": "connect_response",
                "session_id": session_id,
                "accepted": True,
                "reason": "",
            }

            health = client.get("/api/health").json()
            assert health == {"status": "ok", "hosts_online": 1, "active_sessions": 1}

            # SDP offer (Viewer -> Host)
            viewer.send_json(
                {
                    "type": "sdp_offer",
                    "session_id": session_id,
                    "sdp": "offer-sdp",
                    "sdp_type": "offer",
                }
            )
            assert host.receive_json() == {
                "type": "sdp_offer",
                "session_id": session_id,
                "sdp": "offer-sdp",
                "sdp_type": "offer",
            }

            # SDP answer (Host -> Viewer)
            host.send_json(
                {
                    "type": "sdp_answer",
                    "session_id": session_id,
                    "sdp": "answer-sdp",
                    "sdp_type": "answer",
                }
            )
            assert viewer.receive_json() == {
                "type": "sdp_answer",
                "session_id": session_id,
                "sdp": "answer-sdp",
                "sdp_type": "answer",
            }

            # Bidirectional ICE candidates
            viewer.send_json(
                {
                    "type": "ice_candidate",
                    "session_id": session_id,
                    "candidate": {"candidate": "candidate:1", "sdpMid": "0"},
                }
            )
            assert host.receive_json() == {
                "type": "ice_candidate",
                "session_id": session_id,
                "candidate": {"candidate": "candidate:1", "sdpMid": "0"},
            }

            host.send_json(
                {
                    "type": "ice_candidate",
                    "session_id": session_id,
                    "candidate": {"candidate": "candidate:2", "sdpMid": "0"},
                }
            )
            assert viewer.receive_json() == {
                "type": "ice_candidate",
                "session_id": session_id,
                "candidate": {"candidate": "candidate:2", "sdpMid": "0"},
            }

            # End session notifies peer and frees host
            viewer.send_json(
                {
                    "type": "end_session",
                    "session_id": session_id,
                    "reason": "viewer_closed",
                }
            )
            ended_msg = host.receive_json()
            assert ended_msg == {
                "type": "session_ended",
                "session_id": session_id,
                "reason": "viewer_closed",
            }

            health_after = client.get("/api/health").json()
            assert health_after == {"status": "ok", "hosts_online": 1, "active_sessions": 0}


def test_reject_and_host_busy(tmp_path: Path) -> None:
    with _make_client(tmp_path, max_sessions_per_host=1) as client:
        with (
            client.websocket_connect("/ws") as host,
            client.websocket_connect("/ws") as viewer1,
            client.websocket_connect("/ws") as viewer2,
        ):
            host.send_json(
                {
                    "type": "register_host",
                    "desk_id": "123456789",
                    "hostname": "PC",
                    "has_password": False,
                }
            )
            host.receive_json()

            # Viewer 1 opens pending request -> Viewer 2 gets host_busy
            viewer1.send_json(
                {"type": "connect_request", "desk_id": "123456789", "viewer_name": "V1"}
            )
            pending1 = viewer1.receive_json()
            host.receive_json()

            viewer2.send_json(
                {"type": "connect_request", "desk_id": "123456789", "viewer_name": "V2"}
            )
            busy_err = viewer2.receive_json()
            assert busy_err["type"] == "error"
            assert busy_err["code"] == "host_busy"

            # Host rejects Viewer 1
            host.send_json(
                {
                    "type": "connect_response",
                    "session_id": pending1["session_id"],
                    "accepted": False,
                    "reason": "declined_by_user",
                }
            )
            rej = viewer1.receive_json()
            assert rej == {
                "type": "connect_response",
                "session_id": pending1["session_id"],
                "accepted": False,
                "reason": "declined_by_user",
            }

            # Now host is free for Viewer 2
            viewer2.send_json(
                {"type": "connect_request", "desk_id": "123456789", "viewer_name": "V2"}
            )
            pending2 = viewer2.receive_json()
            assert pending2["type"] == "request_pending"
            assert host.receive_json()["viewer_name"] == "V2"


def test_concurrent_multi_viewer_sessions_and_host_busy_limit(tmp_path: Path) -> None:
    with _make_client(tmp_path, max_sessions_per_host=2) as client:
        with (
            client.websocket_connect("/ws") as viewer1,
            client.websocket_connect("/ws") as viewer2,
            client.websocket_connect("/ws") as viewer3,
        ):
            with client.websocket_connect("/ws") as host:
                host.send_json(
                    {
                        "type": "register_host",
                        "desk_id": "654321987",
                        "hostname": "MultiPC",
                        "has_password": False,
                    }
                )
                assert host.receive_json()["ok"] is True

                # Viewer 1 (PC) and Viewer 2 (Phone) connect concurrently
                viewer1.send_json(
                    {"type": "connect_request", "desk_id": "654321987", "viewer_name": "PC"}
                )
                sid1 = viewer1.receive_json()["session_id"]
                assert host.receive_json()["session_id"] == sid1

                viewer2.send_json(
                    {"type": "connect_request", "desk_id": "654321987", "viewer_name": "Phone"}
                )
                sid2 = viewer2.receive_json()["session_id"]
                assert host.receive_json()["session_id"] == sid2
                assert sid1 != sid2

                # Host accepts both sessions
                host.send_json(
                    {"type": "connect_response", "session_id": sid1, "accepted": True, "reason": ""}
                )
                assert viewer1.receive_json()["accepted"] is True

                host.send_json(
                    {"type": "connect_response", "session_id": sid2, "accepted": True, "reason": ""}
                )
                assert viewer2.receive_json()["accepted"] is True

                assert client.get("/api/health").json() == {
                    "status": "ok",
                    "hosts_online": 1,
                    "active_sessions": 2,
                }

                # Viewer 3 hits host_busy while both slots are occupied
                viewer3.send_json(
                    {"type": "connect_request", "desk_id": "654321987", "viewer_name": "Tablet"}
                )
                busy_err = viewer3.receive_json()
                assert busy_err["type"] == "error"
                assert busy_err["code"] == "host_busy"

                # Viewer 1 and Viewer 2 exchange SDP and ICE independently without crosstalk
                viewer1.send_json(
                    {"type": "sdp_offer", "session_id": sid1, "sdp": "offer-1", "sdp_type": "offer"}
                )
                assert host.receive_json() == {
                    "type": "sdp_offer",
                    "session_id": sid1,
                    "sdp": "offer-1",
                    "sdp_type": "offer",
                }
                viewer2.send_json(
                    {"type": "sdp_offer", "session_id": sid2, "sdp": "offer-2", "sdp_type": "offer"}
                )
                assert host.receive_json() == {
                    "type": "sdp_offer",
                    "session_id": sid2,
                    "sdp": "offer-2",
                    "sdp_type": "offer",
                }

                host.send_json(
                    {"type": "sdp_answer", "session_id": sid2, "sdp": "answer-2", "sdp_type": "answer"}
                )
                assert viewer2.receive_json() == {
                    "type": "sdp_answer",
                    "session_id": sid2,
                    "sdp": "answer-2",
                    "sdp_type": "answer",
                }
                host.send_json(
                    {"type": "sdp_answer", "session_id": sid1, "sdp": "answer-1", "sdp_type": "answer"}
                )
                assert viewer1.receive_json() == {
                    "type": "sdp_answer",
                    "session_id": sid1,
                    "sdp": "answer-1",
                    "sdp_type": "answer",
                }

                viewer1.send_json(
                    {
                        "type": "ice_candidate",
                        "session_id": sid1,
                        "candidate": {"candidate": "c-v1", "sdpMid": "0"},
                    }
                )
                assert host.receive_json() == {
                    "type": "ice_candidate",
                    "session_id": sid1,
                    "candidate": {"candidate": "c-v1", "sdpMid": "0"},
                }
                viewer2.send_json(
                    {
                        "type": "ice_candidate",
                        "session_id": sid2,
                        "candidate": {"candidate": "c-v2", "sdpMid": "0"},
                    }
                )
                assert host.receive_json() == {
                    "type": "ice_candidate",
                    "session_id": sid2,
                    "candidate": {"candidate": "c-v2", "sdpMid": "0"},
                }

                # Viewer 2 cannot spoof Viewer 1's session_id
                viewer2.send_json(
                    {
                        "type": "sdp_offer",
                        "session_id": sid1,
                        "sdp": "spoofed-offer",
                        "sdp_type": "offer",
                    }
                )
                spoof_err = viewer2.receive_json()
                assert spoof_err["type"] == "error"
                assert spoof_err["code"] == "unauthorized"

                # Host with 2 sessions must specify session_id when calling end_session
                host.send_json({"type": "end_session"})
                req_err = host.receive_json()
                assert req_err["type"] == "error"
                assert req_err["code"] == "session_id_required"
                assert client.get("/api/health").json() == {
                    "status": "ok",
                    "hosts_online": 1,
                    "active_sessions": 2,
                }

                # Viewer 2 ends its session; Viewer 1 stays active and Viewer 3 can now connect
                viewer2.send_json(
                    {"type": "end_session", "session_id": sid2, "reason": "viewer_closed"}
                )
                assert host.receive_json() == {
                    "type": "session_ended",
                    "session_id": sid2,
                    "reason": "viewer_closed",
                }
                assert client.get("/api/health").json() == {
                    "status": "ok",
                    "hosts_online": 1,
                    "active_sessions": 1,
                }

                # Viewer 1 still relays ICE normally
                host.send_json(
                    {
                        "type": "ice_candidate",
                        "session_id": sid1,
                        "candidate": {"candidate": "c-host-1", "sdpMid": "0"},
                    }
                )
                assert viewer1.receive_json() == {
                    "type": "ice_candidate",
                    "session_id": sid1,
                    "candidate": {"candidate": "c-host-1", "sdpMid": "0"},
                }

                # Viewer 3 connects into the freed slot and is accepted
                viewer3.send_json(
                    {"type": "connect_request", "desk_id": "654321987", "viewer_name": "Tablet"}
                )
                sid3 = viewer3.receive_json()["session_id"]
                assert host.receive_json()["session_id"] == sid3
                host.send_json(
                    {"type": "connect_response", "session_id": sid3, "accepted": True, "reason": ""}
                )
                assert viewer3.receive_json()["accepted"] is True
                assert client.get("/api/health").json() == {
                    "status": "ok",
                    "hosts_online": 1,
                    "active_sessions": 2,
                }

            # Host disconnects abruptly -> BOTH Viewer 1 and Viewer 3 receive peer_disconnected
            assert viewer1.receive_json() == {
                "type": "session_ended",
                "session_id": sid1,
                "reason": "peer_disconnected",
            }
            assert viewer3.receive_json() == {
                "type": "session_ended",
                "session_id": sid3,
                "reason": "peer_disconnected",
            }
            assert client.get("/api/health").json() == {
                "status": "ok",
                "hosts_online": 0,
                "active_sessions": 0,
            }


def test_host_supersede_notifies_all_viewers_host_replaced(tmp_path: Path) -> None:
    with _make_client(tmp_path, max_sessions_per_host=2) as client:
        with (
            client.websocket_connect("/ws") as host1,
            client.websocket_connect("/ws") as viewer1,
            client.websocket_connect("/ws") as viewer2,
            client.websocket_connect("/ws") as host2,
        ):
            host1.send_json(
                {
                    "type": "register_host",
                    "desk_id": "987654321",
                    "hostname": "OldPC",
                    "has_password": False,
                }
            )
            assert host1.receive_json()["ok"] is True

            # Viewer 1 active, Viewer 2 pending
            viewer1.send_json(
                {"type": "connect_request", "desk_id": "987654321", "viewer_name": "V1"}
            )
            sid1 = viewer1.receive_json()["session_id"]
            assert host1.receive_json()["session_id"] == sid1
            host1.send_json(
                {"type": "connect_response", "session_id": sid1, "accepted": True, "reason": ""}
            )
            assert viewer1.receive_json()["accepted"] is True

            viewer2.send_json(
                {"type": "connect_request", "desk_id": "987654321", "viewer_name": "V2"}
            )
            sid2 = viewer2.receive_json()["session_id"]
            assert host1.receive_json()["session_id"] == sid2

            # host2 atomically supersedes host1 -> both viewers get host_replaced
            host2.send_json(
                {
                    "type": "register_host",
                    "desk_id": "987654321",
                    "hostname": "NewPC",
                    "has_password": False,
                }
            )
            assert host2.receive_json() == {
                "type": "registered",
                "ok": True,
                "desk_id": "987654321",
            }
            assert viewer1.receive_json() == {
                "type": "session_ended",
                "session_id": sid1,
                "reason": "host_replaced",
            }
            assert viewer2.receive_json() == {
                "type": "session_ended",
                "session_id": sid2,
                "reason": "host_replaced",
            }

            try:
                host1.receive_json()
                raise AssertionError("Expected host1 to be disconnected with 4001")
            except WebSocketDisconnect as exc:
                assert exc.code == 4001

            assert client.get("/api/health").json() == {
                "status": "ok",
                "hosts_online": 1,
                "active_sessions": 0,
            }


def test_wrong_password_rate_limiting(tmp_path: Path) -> None:
    with _make_client(tmp_path, rate_limit_max=3, rate_limit_window=60.0) as client:
        with (
            client.websocket_connect("/ws") as host,
            client.websocket_connect("/ws", headers={"x-forwarded-for": "10.1.1.1"}) as viewer,
            client.websocket_connect("/ws", headers={"x-forwarded-for": "10.2.2.2"}) as other_viewer,
        ):
            host.send_json(
                {
                    "type": "register_host",
                    "desk_id": "777888999",
                    "hostname": "SecurePC",
                    "has_password": True,
                }
            )
            host.receive_json()

            for attempt in range(3):
                viewer.send_json(
                    {
                        "type": "connect_request",
                        "desk_id": "777888999",
                        "viewer_name": "Attacker",
                        "password": f"guess-{attempt}",
                    }
                )
                pending = viewer.receive_json()
                incoming = host.receive_json()
                assert incoming["password"] == f"guess-{attempt}"

                host.send_json(
                    {
                        "type": "connect_response",
                        "session_id": pending["session_id"],
                        "accepted": False,
                        "reason": "wrong_password",
                    }
                )
                resp = viewer.receive_json()
                assert resp["accepted"] is False
                assert resp["reason"] == "wrong_password"

            # 4th attempt from same IP is blocked by server rate limiter
            viewer.send_json(
                {
                    "type": "connect_request",
                    "desk_id": "777888999",
                    "viewer_name": "Attacker",
                    "password": "guess-3",
                }
            )
            blocked = viewer.receive_json()
            assert blocked["type"] == "error"
            assert blocked["code"] == "rate_limited"

            # Different IP can still request normally
            other_viewer.send_json(
                {
                    "type": "connect_request",
                    "desk_id": "777888999",
                    "viewer_name": "Legit",
                    "password": "secret",
                }
            )
            assert other_viewer.receive_json()["type"] == "request_pending"
            assert host.receive_json()["viewer_name"] == "Legit"


def test_consent_timeout(tmp_path: Path) -> None:
    with _make_client(tmp_path, consent_timeout=0.15) as client:
        with client.websocket_connect("/ws") as host, client.websocket_connect("/ws") as viewer:
            host.send_json(
                {
                    "type": "register_host",
                    "desk_id": "222333444",
                    "hostname": "SlowHost",
                    "has_password": False,
                }
            )
            host.receive_json()

            viewer.send_json(
                {
                    "type": "connect_request",
                    "desk_id": "222333444",
                    "viewer_name": "PatientViewer",
                }
            )
            pending = viewer.receive_json()
            incoming = host.receive_json()
            assert incoming["session_id"] == pending["session_id"]

            # Wait for background consent timeout task to fire
            timeout_err = viewer.receive_json()
            assert timeout_err == {
                "type": "error",
                "code": "timeout",
                "message": "Host did not respond in time",
            }
            host_ended = host.receive_json()
            assert host_ended == {
                "type": "session_ended",
                "session_id": pending["session_id"],
                "reason": "timeout",
            }

            # Host is free to take a new request after timeout
            viewer.send_json(
                {
                    "type": "connect_request",
                    "desk_id": "222333444",
                    "viewer_name": "RetryViewer",
                }
            )
            assert viewer.receive_json()["type"] == "request_pending"
            assert host.receive_json()["viewer_name"] == "RetryViewer"


def test_unexpected_disconnect_cleanup(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        # Case A: Host disconnects abruptly during active session
        with client.websocket_connect("/ws") as viewer:
            with client.websocket_connect("/ws") as host:
                host.send_json(
                    {
                        "type": "register_host",
                        "desk_id": "333444555",
                        "hostname": "PC",
                        "has_password": False,
                    }
                )
                host.receive_json()

                viewer.send_json(
                    {
                        "type": "connect_request",
                        "desk_id": "333444555",
                        "viewer_name": "Viewer",
                    }
                )
                session_id = viewer.receive_json()["session_id"]
                host.receive_json()
                host.send_json(
                    {
                        "type": "connect_response",
                        "session_id": session_id,
                        "accepted": True,
                        "reason": "",
                    }
                )
                assert viewer.receive_json()["accepted"] is True

            # Host context exited -> abrupt disconnect
            ended_for_viewer = viewer.receive_json()
            assert ended_for_viewer == {
                "type": "session_ended",
                "session_id": session_id,
                "reason": "peer_disconnected",
            }
            assert client.get("/api/health").json() == {
                "status": "ok",
                "hosts_online": 0,
                "active_sessions": 0,
            }

        # Case B: Viewer disconnects abruptly -> Host notified and freed
        with client.websocket_connect("/ws") as host:
            host.send_json(
                {
                    "type": "register_host",
                    "desk_id": "333444555",
                    "hostname": "PC",
                    "has_password": False,
                }
            )
            host.receive_json()

            with client.websocket_connect("/ws") as viewer:
                viewer.send_json(
                    {
                        "type": "connect_request",
                        "desk_id": "333444555",
                        "viewer_name": "TempViewer",
                    }
                )
                session_id = viewer.receive_json()["session_id"]
                host.receive_json()

            ended_for_host = host.receive_json()
            assert ended_for_host == {
                "type": "session_ended",
                "session_id": session_id,
                "reason": "peer_disconnected",
            }
            assert client.get("/api/health").json() == {
                "status": "ok",
                "hosts_online": 1,
                "active_sessions": 0,
            }


def test_ping_pong_and_malformed_messages(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}

            ws.send_text("not-valid-json")
            assert ws.receive_json()["code"] == "invalid_json"

            ws.send_json(["not", "an", "object"])
            assert ws.receive_json()["code"] == "invalid_message"

            ws.send_json({"type": "bogus_msg"})
            assert ws.receive_json()["code"] == "unknown_type"


def test_auth_token_relay_omission_and_rate_limit(tmp_path: Path) -> None:
    with _make_client(tmp_path, rate_limit_max=2, rate_limit_window=60.0) as client:
        with (
            client.websocket_connect("/ws") as host,
            client.websocket_connect("/ws", headers={"x-forwarded-for": "10.9.9.1"}) as viewer,
        ):
            host.send_json(
                {
                    "type": "register_host",
                    "desk_id": "555666777",
                    "hostname": "TokenPC",
                    "has_password": True,
                }
            )
            assert host.receive_json()["ok"] is True

            # 1. Without auth_token, key must NOT appear on either side.
            viewer.send_json(
                {
                    "type": "connect_request",
                    "desk_id": "555666777",
                    "viewer_name": "ViewerA",
                    "password": "pw",
                }
            )
            sid1 = viewer.receive_json()["session_id"]
            incoming1 = host.receive_json()
            assert "auth_token" not in incoming1

            host.send_json(
                {
                    "type": "connect_response",
                    "session_id": sid1,
                    "accepted": True,
                    "reason": "",
                }
            )
            resp1 = viewer.receive_json()
            assert "auth_token" not in resp1
            viewer.send_json({"type": "end_session", "session_id": sid1, "reason": "done"})
            assert host.receive_json()["type"] == "session_ended"

            # 2. Bidirectional relay when auth_token is present.
            tok_req = "a" * 64
            tok_resp = "b" * 64
            viewer.send_json(
                {
                    "type": "connect_request",
                    "desk_id": "555666777",
                    "viewer_name": "ViewerA",
                    "auth_token": f"  {tok_req}  ",
                }
            )
            sid2 = viewer.receive_json()["session_id"]
            incoming2 = host.receive_json()
            assert incoming2["auth_token"] == tok_req

            host.send_json(
                {
                    "type": "connect_response",
                    "session_id": sid2,
                    "accepted": True,
                    "reason": "",
                    "auth_token": f" {tok_resp} ",
                }
            )
            resp2 = viewer.receive_json()
            assert resp2["accepted"] is True
            assert resp2["auth_token"] == tok_resp
            viewer.send_json({"type": "end_session", "session_id": sid2, "reason": "done"})
            assert host.receive_json()["type"] == "session_ended"

            # 3. Repeated invalid_auth_token triggers rate limiting.
            for _ in range(2):
                viewer.send_json(
                    {
                        "type": "connect_request",
                        "desk_id": "555666777",
                        "viewer_name": "ViewerA",
                        "auth_token": "c" * 64,
                    }
                )
                sid_bad = viewer.receive_json()["session_id"]
                assert host.receive_json()["auth_token"] == "c" * 64
                host.send_json(
                    {
                        "type": "connect_response",
                        "session_id": sid_bad,
                        "accepted": False,
                        "reason": "invalid_auth_token",
                        "auth_token": "should-be-dropped",
                    }
                )
                rej = viewer.receive_json()
                assert rej == {
                    "type": "connect_response",
                    "session_id": sid_bad,
                    "accepted": False,
                    "reason": "invalid_auth_token",
                }

            viewer.send_json(
                {
                    "type": "connect_request",
                    "desk_id": "555666777",
                    "viewer_name": "ViewerA",
                    "auth_token": "c" * 64,
                }
            )
            blocked = viewer.receive_json()
            assert blocked["type"] == "error"
            assert blocked["code"] == "rate_limited"


def test_ice_config_ephemeral_turn_no_store_and_trusted_proxy_ip(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from server.main import _extract_client_ip

    settings = Settings(
        ice_servers=[{"urls": "stun:stun.l.google.com:19302"}],
        turn_urls=["turn:desk.example.com:3478?transport=udp"],
        turn_secret="ephemeral-secret",
        turn_ttl=3600,
        trusted_proxies=("127.0.0.1", "172.18.0.0/16"),
        web_dir=tmp_path / "nonexistent_web",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        resp = client.get("/api/ice-config")
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "no-store"
        servers = resp.json()["iceServers"]
        assert len(servers) == 2
        assert servers[1]["urls"] == ["turn:desk.example.com:3478?transport=udp"]
        assert servers[1]["username"].endswith(":webdesk")
        assert servers[1]["credential"]

    # Trusted Docker bridge CIDR honors CF-Connecting-IP -> X-Forwarded-For -> X-Real-IP
    ws_cf = SimpleNamespace(
        client=SimpleNamespace(host="172.18.0.2"),
        headers={"cf-connecting-ip": "198.51.100.9", "x-forwarded-for": "198.51.100.1"},
    )
    assert _extract_client_ip(ws_cf, ("127.0.0.1", "172.18.0.0/16")) == "198.51.100.9"  # type: ignore[arg-type]

    ws_xff_mapped = SimpleNamespace(
        client=SimpleNamespace(host="::ffff:172.18.0.5"),
        headers={"x-forwarded-for": "203.0.113.7, 172.18.0.1"},
    )
    assert _extract_client_ip(ws_xff_mapped, ("127.0.0.1", "172.18.0.0/16")) == "203.0.113.7"  # type: ignore[arg-type]

    ws_real = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"x-real-ip": "198.51.100.42"},
    )
    assert _extract_client_ip(ws_real, ("127.0.0.1", "172.18.0.0/16")) == "198.51.100.42"  # type: ignore[arg-type]

    # Untrusted peer cannot spoof proxy headers
    ws_spoof = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.55"),
        headers={
            "cf-connecting-ip": "1.1.1.1",
            "x-forwarded-for": "2.2.2.2",
            "x-real-ip": "3.3.3.3",
        },
    )
    assert _extract_client_ip(ws_spoof, ("127.0.0.1", "172.18.0.0/16")) == "203.0.113.55"  # type: ignore[arg-type]


def test_cloudflare_turn_fetch_caching_and_fallback(tmp_path: Path, monkeypatch) -> None:
    import json
    import urllib.error

    import server.config as cfg_mod
    import server.main as main_mod

    captured_requests: list[object] = []

    class _FakeResp:
        def __init__(self, status: int, body: dict) -> None:
            self.status = status
            self._data = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._data

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    # 1. Single-object iceServers shape from Cloudflare API is wrapped into a list
    def _urlopen_single(req, timeout=4.0):
        captured_requests.append(req)
        return _FakeResp(
            200,
            {
                "iceServers": {
                    "urls": ["turn:turn.cloudflare.com:3478?transport=udp"],
                    "username": "cf-user",
                    "credential": "cf-cred",
                }
            },
        )

    monkeypatch.setattr(cfg_mod.urllib.request, "urlopen", _urlopen_single)
    res_single = cfg_mod.fetch_cloudflare_turn_ice_servers("key-123", "tok-abc", ttl=999999)
    assert res_single == [
        {
            "urls": ["turn:turn.cloudflare.com:3478?transport=udp"],
            "username": "cf-user",
            "credential": "cf-cred",
        }
    ]
    req0 = captured_requests[0]
    assert req0.full_url == (  # type: ignore[attr-defined]
        "https://rtc.live.cloudflare.com/v1/turn/keys/key-123/credentials/generate-ice-servers"
    )
    assert req0.get_method() == "POST"  # type: ignore[attr-defined]
    assert req0.get_header("Authorization") == "Bearer tok-abc"  # type: ignore[attr-defined]
    ua = req0.get_header("User-agent")  # type: ignore[attr-defined]
    assert isinstance(ua, str) and ua and not ua.startswith("Python-urllib")
    assert json.loads(req0.data.decode("utf-8")) == {"ttl": 86400}  # type: ignore[attr-defined]

    # 1b. Production 201 response with iceServers as a 2-element list is returned intact
    cf_list_payload = [
        {"urls": ["stun:stun.cloudflare.com:3478"]},
        {
            "urls": ["turn:turn.cloudflare.com:3478?transport=udp"],
            "username": "cf-u",
            "credential": "cf-p",
        },
    ]

    def _urlopen_list(_req, timeout=4.0):
        return _FakeResp(201, {"iceServers": cf_list_payload})

    monkeypatch.setattr(cfg_mod.urllib.request, "urlopen", _urlopen_list)
    res_list = cfg_mod.fetch_cloudflare_turn_ice_servers("key-123", "tok-abc")
    assert res_list == cf_list_payload

    # 2. Network error falls back safely to []
    def _urlopen_fail(_req, timeout=4.0):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(cfg_mod.urllib.request, "urlopen", _urlopen_fail)
    assert cfg_mod.fetch_cloudflare_turn_ice_servers("key-123", "tok-abc") == []

    # 3. /api/ice-config caches CF TURN response for 10 minutes (600s)
    fake_now = [100.0]
    fetch_calls: list[tuple[str, str, int]] = []

    def _fake_fetch(key_id: str, token: str, ttl: int):
        fetch_calls.append((key_id, token, ttl))
        return [
            {
                "urls": [f"turn:cf{len(fetch_calls)}.cloudflare.com:3478?transport=udp"],
                "username": f"u{len(fetch_calls)}",
                "credential": f"p{len(fetch_calls)}",
            }
        ]

    monkeypatch.setattr(main_mod, "fetch_cloudflare_turn_ice_servers", _fake_fetch)
    monkeypatch.setattr(main_mod.time, "monotonic", lambda: fake_now[0])

    settings = Settings(
        ice_servers=[{"urls": "stun:stun.l.google.com:19302"}],
        cf_turn_key_id="cf-key",
        cf_turn_api_token="cf-token",
        turn_ttl=7200,
        web_dir=tmp_path / "nonexistent_web",
    )
    with TestClient(create_app(settings)) as client:
        r1 = client.get("/api/ice-config")
        assert r1.status_code == 200
        assert r1.headers.get("Cache-Control") == "no-store"
        assert len(fetch_calls) == 1
        assert r1.json()["iceServers"][1]["username"] == "u1"

        fake_now[0] += 599.0
        r2 = client.get("/api/ice-config")
        assert r2.status_code == 200
        assert len(fetch_calls) == 1
        assert r2.json()["iceServers"][1]["username"] == "u1"

        fake_now[0] += 2.0
        r3 = client.get("/api/ice-config")
        assert r3.status_code == 200
        assert len(fetch_calls) == 2
        assert r3.json()["iceServers"][1]["username"] == "u2"

    # 4. When CF API fails on cold cache, /api/ice-config still serves HTTP 200 with base STUN
    monkeypatch.setattr(main_mod, "fetch_cloudflare_turn_ice_servers", lambda *_a, **_kw: [])
    with TestClient(create_app(settings)) as client_fallback:
        rf = client_fallback.get("/api/ice-config")
        assert rf.status_code == 200
        assert rf.json()["iceServers"] == [{"urls": "stun:stun.l.google.com:19302"}]


def test_request_pending_host_name_and_query_hosts(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        with client.websocket_connect("/ws") as host, client.websocket_connect("/ws") as viewer:
            host.send_json(
                {
                    "type": "register_host",
                    "desk_id": "111222333",
                    "hostname": "nuc onyx",
                    "has_password": False,
                }
            )
            assert host.receive_json()["ok"] is True

            # request_pending returns current host_name
            viewer.send_json(
                {"type": "connect_request", "desk_id": "111222333", "viewer_name": "Web"}
            )
            pending1 = viewer.receive_json()
            assert pending1["type"] == "request_pending"
            assert pending1["host_name"] == "nuc onyx"
            host.receive_json()
            host.send_json(
                {
                    "type": "connect_response",
                    "session_id": pending1["session_id"],
                    "accepted": False,
                    "reason": "declined_by_user",
                }
            )
            viewer.receive_json()

            # Updating alias via register_host updates host_name dynamically
            host.send_json(
                {
                    "type": "register_host",
                    "desk_id": "111222333",
                    "hostname": "lap-home",
                    "has_password": False,
                }
            )
            assert host.receive_json()["ok"] is True

            viewer.send_json(
                {"type": "connect_request", "desk_id": "111 222 333", "viewer_name": "Web"}
            )
            pending2 = viewer.receive_json()
            assert pending2["host_name"] == "lap-home"
            host.receive_json()

            # query_hosts returns online/offline status & enforces max 20 entries
            desk_ids = ["111 222 333", "bad-id"] + [f"{900000000 + i}" for i in range(25)]
            viewer.send_json({"type": "query_hosts", "desk_ids": desk_ids})
            info = viewer.receive_json()
            assert info["type"] == "hosts_info"
            hosts = info["hosts"]
            assert len(hosts) <= 20
            assert hosts["111222333"] == {"online": True, "host_name": "lap-home"}
            assert hosts["900000000"] == {"online": False, "host_name": ""}
            assert "900000018" not in hosts

            # Invalid desk_ids type returns invalid_message error
            viewer.send_json({"type": "query_hosts", "desk_ids": "111222333"})
            assert viewer.receive_json()["code"] == "invalid_message"
