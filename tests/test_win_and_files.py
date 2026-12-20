"""Unit tests for Windows integration helpers, mutex wait, and DataChannel file transfer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from host_agent.file_transfer import (
    FILE_CHUNK_SIZE,
    MAX_CONCURRENT_TRANSFERS,
    attach_file_channel,
    sanitize_filename,
)
from host_agent.single_instance import SingleInstanceGuard
from host_agent.win_integration import (
    RUN_REG_PATH,
    RUN_VALUE_NAME,
    is_autostart_enabled,
    relaunch_as_admin,
    set_autostart_enabled,
)


class _FakeRegKey:
    def __init__(self, store: dict[tuple[str, str], str]) -> None:
        self._store = store

    def __enter__(self) -> _FakeRegKey:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _FakeWinReg:
    HKEY_CURRENT_USER = 0x80000001
    KEY_READ = 0x20019
    KEY_SET_VALUE = 0x0002
    REG_SZ = 1

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def CreateKeyEx(self, _root: int, subkey: str, _reserved: int, _access: int) -> _FakeRegKey:
        return _FakeRegKey(self.values)

    def OpenKey(self, _root: int, subkey: str, _reserved: int, _access: int) -> _FakeRegKey:
        self._current_subkey = subkey
        return _FakeRegKey(self.values)

    def SetValueEx(self, _key: _FakeRegKey, name: str, _reserved: int, _reg_type: int, value: str) -> None:
        self.values[(RUN_REG_PATH, name)] = value

    def QueryValueEx(self, _key: _FakeRegKey, name: str) -> tuple[str, int]:
        k = (RUN_REG_PATH, name)
        if k not in self.values:
            raise FileNotFoundError(name)
        return self.values[k], self.REG_SZ

    def DeleteValue(self, _key: _FakeRegKey, name: str) -> None:
        k = (RUN_REG_PATH, name)
        if k not in self.values:
            raise FileNotFoundError(name)
        del self.values[k]


class _FakeFileChannel:
    def __init__(self, *, ready_state: str = "open") -> None:
        self.readyState = ready_state
        self.bufferedAmount = 0
        self.handlers: dict[str, Any] = {}
        self.sent_json: list[dict[str, Any]] = []
        self.sent_binary: list[bytes] = []

    def on(self, event: str):
        def decorator(fn):
            self.handlers[event] = fn
            return fn

        return decorator

    def send(self, payload: str | bytes) -> None:
        if isinstance(payload, (bytes, bytearray, memoryview)):
            self.sent_binary.append(bytes(payload))
        else:
            self.sent_json.append(json.loads(payload))

    def emit_close(self) -> None:
        self.readyState = "closed"
        handler = self.handlers.get("close")
        if handler is not None:
            handler()


async def _wait_for(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("Timed out waiting for condition")
        await asyncio.sleep(0.01)


class TestWinIntegration:
    def test_autostart_enable_read_disable_with_fake_registry(self) -> None:
        fake_reg = _FakeWinReg()

        assert is_autostart_enabled(reg_module=fake_reg) is False
        assert (
            set_autostart_enabled(
                True,
                command='"C:\\WebDeskHost.exe" --start-minimized',
                reg_module=fake_reg,
            )
            is True
        )
        assert is_autostart_enabled(reg_module=fake_reg) is True
        assert (
            fake_reg.values[(RUN_REG_PATH, RUN_VALUE_NAME)]
            == '"C:\\WebDeskHost.exe" --start-minimized'
        )

        assert set_autostart_enabled(False, reg_module=fake_reg) is True
        assert is_autostart_enabled(reg_module=fake_reg) is False
        # Deleting again when absent succeeds cleanly.
        assert set_autostart_enabled(False, reg_module=fake_reg) is True

    def test_relaunch_as_admin_handles_uac_accept_and_cancel(self) -> None:
        captured_calls: list[tuple[Any, ...]] = []

        def _accept(*args: Any) -> int:
            captured_calls.append(args)
            return 42

        def _cancel(*args: Any) -> int:
            captured_calls.append(args)
            return 5

        assert relaunch_as_admin(shell_execute_fn=_accept) is True
        assert captured_calls[-1][1] == "runas"
        params = str(captured_calls[-1][3])
        assert "--wait-for-mutex" in params
        assert "10" in params
        assert captured_calls[-1][5] == 1

        assert relaunch_as_admin(shell_execute_fn=_cancel) is False

    def test_single_instance_guard_waits_for_releasing_thread(self) -> None:
        mutex_name = f"Local\\WebDeskWaitTest_{uuid.uuid4().hex}"
        holder = SingleInstanceGuard(mutex_name=mutex_name)
        waiter = SingleInstanceGuard(mutex_name=mutex_name)
        too_short = SingleInstanceGuard(mutex_name=mutex_name)

        assert holder.acquire() is True
        assert too_short.acquire(timeout=0.05, poll_interval=0.02) is False

        def _release_later() -> None:
            time.sleep(0.12)
            holder.release()

        t = threading.Thread(target=_release_later, daemon=True)
        t.start()
        try:
            start = time.monotonic()
            assert waiter.acquire(timeout=0.35, poll_interval=0.02) is True
            elapsed = time.monotonic() - start
            assert elapsed >= 0.09
            assert waiter.acquired is True
        finally:
            t.join(timeout=1.0)
            waiter.release()
            too_short.release()
            holder.release()


class TestSanitizeFilename:
    def test_sanitize_filename_blocks_traversal_reserved_and_special_chars(self) -> None:
        assert sanitize_filename("../../Windows/System32/cmd.exe") == "cmd.exe"
        assert sanitize_filename(r"C:\Temp\..\evil.bat") == "evil.bat"
        assert sanitize_filename("CON.txt") == "file_CON.txt"
        assert sanitize_filename("CON .txt") == "file_CON .txt"
        assert sanitize_filename("COM1   .log") == "file_COM1   .log"
        assert sanitize_filename("CONIN$") == "file_CONIN$"
        assert sanitize_filename("CONOUT$.txt") == "file_CONOUT$.txt"
        assert sanitize_filename("aux") == "file_aux"
        assert sanitize_filename("COM1.log") == "file_COM1.log"
        assert sanitize_filename('a<b>c:d"e|f?g*h.txt') == "abcdefgh.txt"
        assert sanitize_filename("  ..report..  ") == "report"

        long_name = ("A" * 240) + ".tar.gz"
        safe_long = sanitize_filename(long_name)
        assert len(safe_long) <= 180
        assert safe_long.endswith(".gz")

        for bad in ("", "   ", ".", "..", "///", ":::"):
            with pytest.raises(ValueError):
                sanitize_filename(bad)


class TestFileTransferChannel:
    def test_chunk_size_stays_under_sctp_limit(self) -> None:
        assert FILE_CHUNK_SIZE == 49152
        assert FILE_CHUNK_SIZE + 16 <= 65536

    def test_fs_list_upload_dedupe_cancel_close_and_overflow(self, tmp_path: Path) -> None:
        async def _run() -> None:
            transfers_dir = tmp_path / "transfers"
            transfers_dir.mkdir()
            (transfers_dir / "alpha.txt").write_bytes(b"hello")
            (transfers_dir / "sub_dir").mkdir()
            (transfers_dir / ".hidden.0123456789abcdef.part").write_bytes(b"partial")

            enabled = True
            channel = _FakeFileChannel()
            events: list[dict[str, Any]] = []
            attach_file_channel(
                channel,
                is_enabled_fn=lambda: enabled,
                default_dir=transfers_dir,
                allowed_roots=[transfers_dir],
                on_transfer_event=events.append,
            )

            assert channel.sent_json[0]["type"] == "fs_status"
            assert channel.sent_json[0]["enabled"] is True

            # 1. fs_list returns roots, sorted entries, hides WebDesk .part temp files
            channel.handlers["message"](json.dumps({"type": "fs_list", "path": str(transfers_dir)}))
            await _wait_for(lambda: any(m.get("type") == "fs_list_result" for m in channel.sent_json))
            list_msg = [m for m in channel.sent_json if m.get("type") == "fs_list_result"][-1]
            assert list_msg["roots"]
            names = [e["name"] for e in list_msg["entries"]]
            assert names == ["sub_dir", "alpha.txt"]
            assert all(not n.endswith(".part") for n in names)

            # 2. Multi-chunk binary upload matches SHA-256 and never overwrites duplicates
            payload = bytes((i * 37) % 256 for i in range(FILE_CHUNK_SIZE * 2 + 1234))
            expected_sha = hashlib.sha256(payload).hexdigest()

            for tid, expected_name in (
                ("0000000000000001", "sample.bin"),
                ("0000000000000002", "sample (1).bin"),
            ):
                channel.handlers["message"](
                    json.dumps(
                        {
                            "type": "upload_start",
                            "transfer_id": tid,
                            "name": "sample.bin",
                            "size": len(payload),
                        }
                    )
                )
                await _wait_for(
                    lambda t=tid: any(
                        m.get("type") == "upload_ready" and m.get("transfer_id") == t
                        for m in channel.sent_json
                    )
                )
                tid_b = tid.encode("ascii")
                for offset in range(0, len(payload), FILE_CHUNK_SIZE):
                    channel.handlers["message"](tid_b + payload[offset : offset + FILE_CHUNK_SIZE])
                channel.handlers["message"](json.dumps({"type": "upload_end", "transfer_id": tid}))

                await _wait_for(
                    lambda t=tid: any(
                        m.get("type") == "upload_complete" and m.get("transfer_id") == t
                        for m in channel.sent_json
                    )
                )
                saved = transfers_dir / expected_name
                assert saved.is_file()
                assert hashlib.sha256(saved.read_bytes()).hexdigest() == expected_sha
                assert any(
                    m.get("type") == "upload_complete"
                    and m.get("transfer_id") == tid
                    and m.get("saved_name") == expected_name
                    for m in channel.sent_json
                )
            assert len(events) == 2

            # 3. Upload cancelled mid-flight deletes .part completely
            tid_cancel = "0000000000000003"
            channel.handlers["message"](
                json.dumps(
                    {
                        "type": "upload_start",
                        "transfer_id": tid_cancel,
                        "name": "cancelme.bin",
                        "size": 1000,
                    }
                )
            )
            await _wait_for(
                lambda: any(
                    m.get("type") == "upload_ready" and m.get("transfer_id") == tid_cancel
                    for m in channel.sent_json
                )
            )
            channel.handlers["message"](tid_cancel.encode("ascii") + b"x" * 100)
            await _wait_for(lambda: bool(list(transfers_dir.glob(f"*.{tid_cancel}.part"))))
            channel.handlers["message"](
                json.dumps({"type": "transfer_cancel", "transfer_id": tid_cancel})
            )
            await _wait_for(lambda: not list(transfers_dir.glob(f"*.{tid_cancel}.part")))
            assert any(
                m.get("type") == "transfer_cancelled" and m.get("transfer_id") == tid_cancel
                for m in channel.sent_json
            )

            # 4. Upload exceeding declared size is rejected and deletes .part
            tid_over = "0000000000000004"
            channel.handlers["message"](
                json.dumps(
                    {
                        "type": "upload_start",
                        "transfer_id": tid_over,
                        "name": "overflow.bin",
                        "size": 50,
                    }
                )
            )
            await _wait_for(
                lambda: any(
                    m.get("type") == "upload_ready" and m.get("transfer_id") == tid_over
                    for m in channel.sent_json
                )
            )
            channel.handlers["message"](tid_over.encode("ascii") + b"z" * 51)
            await _wait_for(lambda: not list(transfers_dir.glob(f"*.{tid_over}.part")))
            assert any(
                m.get("type") == "transfer_error"
                and m.get("transfer_id") == tid_over
                and m.get("direction") == "upload"
                for m in channel.sent_json
            )

            # 5. Download multi-chunk binary file matches SHA-256 and respects 65536 SCTP ceiling
            src_file = transfers_dir / "sample.bin"
            tid_dl = "0000000000000005"
            channel.handlers["message"](
                json.dumps(
                    {
                        "type": "download_request",
                        "transfer_id": tid_dl,
                        "path": str(src_file),
                    }
                )
            )
            await _wait_for(
                lambda: any(
                    m.get("type") == "download_end" and m.get("transfer_id") == tid_dl
                    for m in channel.sent_json
                )
            )
            dl_packets = [
                pkt
                for pkt in channel.sent_binary
                if pkt[:16].decode("ascii") == tid_dl
            ]
            assert dl_packets
            assert all(len(pkt) <= 65536 for pkt in dl_packets)
            dl_bytes = b"".join(pkt[16:] for pkt in dl_packets)
            assert hashlib.sha256(dl_bytes).hexdigest() == expected_sha

            # 6. Disabled mode blocks fs_list, upload_start, and download_request
            enabled = False
            before_count = len(channel.sent_json)
            channel.handlers["message"](json.dumps({"type": "fs_list", "path": ""}))
            await _wait_for(lambda: len(channel.sent_json) > before_count)
            assert channel.sent_json[-1] == {
                "type": "fs_error",
                "code": "disabled",
                "message": "Truyền file đang bị tắt trên máy Host.",
            }
            channel.handlers["message"](
                json.dumps(
                    {
                        "type": "upload_start",
                        "transfer_id": "0000000000000006",
                        "name": "blocked.bin",
                        "size": 10,
                    }
                )
            )
            assert channel.sent_json[-1]["type"] == "transfer_error"
            assert channel.sent_json[-1]["direction"] == "upload"
            channel.handlers["message"](
                json.dumps(
                    {
                        "type": "download_request",
                        "transfer_id": "0000000000000007",
                        "path": str(src_file),
                    }
                )
            )
            assert channel.sent_json[-1]["type"] == "transfer_error"
            assert channel.sent_json[-1]["direction"] == "download"

            # 7. Closing channel deletes active .part temp files
            enabled = True
            tid_close = "0000000000000008"
            channel.handlers["message"](
                json.dumps(
                    {
                        "type": "upload_start",
                        "transfer_id": tid_close,
                        "name": "dangling.bin",
                        "size": 500,
                    }
                )
            )
            await _wait_for(
                lambda: any(
                    m.get("type") == "upload_ready" and m.get("transfer_id") == tid_close
                    for m in channel.sent_json
                )
            )
            channel.handlers["message"](tid_close.encode("ascii") + b"a" * 50)
            await _wait_for(lambda: bool(list(transfers_dir.glob(f"*.{tid_close}.part"))))
            channel.emit_close()
            await _wait_for(lambda: not list(transfers_dir.glob(f"*.{tid_close}.part")))

        asyncio.run(_run())

    def test_disable_mid_upload_aborts_immediately_and_cleans_part(self, tmp_path: Path) -> None:
        async def _run() -> None:
            transfers_dir = tmp_path / "transfers"
            transfers_dir.mkdir()
            enabled = True
            channel = _FakeFileChannel()
            controller = attach_file_channel(
                channel,
                is_enabled_fn=lambda: enabled,
                default_dir=transfers_dir,
                allowed_roots=[transfers_dir],
            )
            try:
                tid = "1111111111111111"
                channel.handlers["message"](
                    json.dumps(
                        {
                            "type": "upload_start",
                            "transfer_id": tid,
                            "name": "mid_abort.bin",
                            "size": 1000,
                        }
                    )
                )
                await _wait_for(
                    lambda: any(
                        m.get("type") == "upload_ready" and m.get("transfer_id") == tid
                        for m in channel.sent_json
                    )
                )
                channel.handlers["message"](tid.encode("ascii") + b"m" * 128)
                await _wait_for(lambda: bool(list(transfers_dir.glob(f"*.{tid}.part"))))

                enabled = False
                controller.notify_enabled_changed()

                assert any(
                    m.get("type") == "fs_status" and m.get("enabled") is False
                    for m in channel.sent_json
                )
                assert any(
                    m.get("type") == "transfer_error"
                    and m.get("transfer_id") == tid
                    and m.get("direction") == "upload"
                    for m in channel.sent_json
                )
                await _wait_for(lambda: not list(transfers_dir.glob(f"*.{tid}.part")))
            finally:
                channel.emit_close()

        asyncio.run(_run())

    def test_sandbox_blocks_sensitive_and_outside_paths_and_limits_concurrency(
        self,
        tmp_path: Path,
    ) -> None:
        async def _run() -> None:
            transfers_dir = tmp_path / "transfers"
            transfers_dir.mkdir()
            outside_file = tmp_path / "outside_secret.txt"
            outside_file.write_bytes(b"top-secret")
            ssh_dir = transfers_dir / ".ssh"
            ssh_dir.mkdir()
            (ssh_dir / "id_rsa").write_bytes(b"fake-key")
            startup_dir = transfers_dir / "Start Menu" / "Programs" / "Startup"
            startup_dir.mkdir(parents=True)

            channel = _FakeFileChannel()
            attach_file_channel(
                channel,
                is_enabled_fn=lambda: True,
                default_dir=transfers_dir,
                allowed_roots=[transfers_dir],
            )
            try:
                blocked_targets = [
                    str(outside_file),
                    str(tmp_path),
                    str(ssh_dir / "id_rsa"),
                    r"C:\Windows\System32",
                ]
                appdata = os.environ.get("APPDATA")
                if appdata:
                    blocked_targets.append(str(Path(appdata) / "WebDesk" / "host_config.json"))
                    blocked_targets.append(
                        str(
                            Path(appdata)
                            / "Microsoft"
                            / "Windows"
                            / "Start Menu"
                            / "Programs"
                            / "Startup"
                        )
                    )

                for idx, target in enumerate(blocked_targets):
                    before = len(channel.sent_json)
                    channel.handlers["message"](json.dumps({"type": "fs_list", "path": target}))
                    await _wait_for(
                        lambda b=before: any(
                            m.get("type") == "fs_error" for m in channel.sent_json[b:]
                        )
                    )
                    err_msg = [m for m in channel.sent_json[before:] if m.get("type") == "fs_error"][-1]
                    assert "Access denied" in err_msg["message"]

                    tid = f"222222222222220{idx}"
                    before_dl = len(channel.sent_json)
                    channel.handlers["message"](
                        json.dumps({"type": "download_request", "transfer_id": tid, "path": target})
                    )
                    await _wait_for(lambda b=before_dl: len(channel.sent_json) > b)
                    assert any(
                        m.get("type") == "transfer_error" and m.get("transfer_id") == tid
                        for m in channel.sent_json
                    )

                # Uploading outside sandbox must also fail.
                tid_up_bad = "3333333333333333"
                channel.handlers["message"](
                    json.dumps(
                        {
                            "type": "upload_start",
                            "transfer_id": tid_up_bad,
                            "name": "evil.bat",
                            "size": 10,
                            "target_dir": str(tmp_path),
                        }
                    )
                )
                await _wait_for(
                    lambda: any(
                        m.get("type") == "transfer_error" and m.get("transfer_id") == tid_up_bad
                        for m in channel.sent_json
                    )
                )

                # Concurrency cap rejects the (MAX_CONCURRENT_TRANSFERS + 1)th simultaneous upload.
                assert MAX_CONCURRENT_TRANSFERS == 2
                for n in range(MAX_CONCURRENT_TRANSFERS):
                    tid_c = f"444444444444440{n}"
                    channel.handlers["message"](
                        json.dumps(
                            {
                                "type": "upload_start",
                                "transfer_id": tid_c,
                                "name": f"c{n}.bin",
                                "size": 100,
                            }
                        )
                    )
                    await _wait_for(
                        lambda t=tid_c: any(
                            m.get("type") == "upload_ready" and m.get("transfer_id") == t
                            for m in channel.sent_json
                        )
                    )

                tid_extra = "4444444444444499"
                channel.handlers["message"](
                    json.dumps(
                        {
                            "type": "upload_start",
                            "transfer_id": tid_extra,
                            "name": "extra.bin",
                            "size": 100,
                        }
                    )
                )
                assert any(
                    m.get("type") == "transfer_error"
                    and m.get("transfer_id") == tid_extra
                    and "concurrent" in m.get("message", "").lower()
                    for m in channel.sent_json
                )
            finally:
                channel.emit_close()

        asyncio.run(_run())

    def test_uncreated_default_dir_explicit_path_and_error_roots(self, tmp_path: Path) -> None:
        async def _run() -> None:
            missing_default = tmp_path / "Downloads" / "WebDesk"
            other_root = tmp_path / "Desktop"
            other_root.mkdir()
            assert not missing_default.exists()

            channel = _FakeFileChannel()
            attach_file_channel(
                channel,
                is_enabled_fn=lambda: True,
                default_dir=missing_default,
                allowed_roots=[other_root],
            )
            try:
                # Background fs_status includes roots even while default_dir is not yet created.
                await _wait_for(
                    lambda: any(
                        m.get("type") == "fs_status" and isinstance(m.get("roots"), list)
                        for m in channel.sent_json
                    )
                )
                status_with_roots = [
                    m
                    for m in channel.sent_json
                    if m.get("type") == "fs_status" and isinstance(m.get("roots"), list)
                ][-1]
                status_labels = {r["label"] for r in status_with_roots["roots"]}
                assert {"Transfers", "Desktop"}.issubset(status_labels)

                # Case 1: explicit fs_list for missing default_dir auto-creates it and succeeds.
                channel.handlers["message"](
                    json.dumps({"type": "fs_list", "path": str(missing_default)})
                )
                await _wait_for(
                    lambda: any(m.get("type") == "fs_list_result" for m in channel.sent_json)
                )
                assert missing_default.is_dir() is True
                list_msg = [m for m in channel.sent_json if m.get("type") == "fs_list_result"][-1]
                assert list_msg["entries"] == []
                assert {"Transfers", "Desktop"}.issubset({r["label"] for r in list_msg["roots"]})

                # Case 2: removing default_dir then uploading with explicit target_dir recreates it.
                missing_default.rmdir()
                assert not missing_default.exists()
                payload = b"hello recreated transfers dir"
                tid = "5555555555555555"
                channel.handlers["message"](
                    json.dumps(
                        {
                            "type": "upload_start",
                            "transfer_id": tid,
                            "name": "fresh.txt",
                            "size": len(payload),
                            "target_dir": str(missing_default),
                        }
                    )
                )
                await _wait_for(
                    lambda: any(
                        m.get("type") == "upload_ready" and m.get("transfer_id") == tid
                        for m in channel.sent_json
                    )
                )
                channel.handlers["message"](tid.encode("ascii") + payload)
                channel.handlers["message"](json.dumps({"type": "upload_end", "transfer_id": tid}))
                await _wait_for(
                    lambda: any(
                        m.get("type") == "upload_complete" and m.get("transfer_id") == tid
                        for m in channel.sent_json
                    )
                )
                assert missing_default.is_dir() is True
                saved = missing_default / "fresh.txt"
                assert saved.is_file()
                assert hashlib.sha256(saved.read_bytes()).hexdigest() == hashlib.sha256(payload).hexdigest()

                # Case 3: missing non-default subdir is NOT auto-created and fs_error returns roots.
                deleted_subdir = other_root / "DeletedSubdir"
                assert not deleted_subdir.exists()
                before = len(channel.sent_json)
                channel.handlers["message"](
                    json.dumps({"type": "fs_list", "path": str(deleted_subdir)})
                )
                await _wait_for(
                    lambda b=before: any(
                        m.get("type") == "fs_error" for m in channel.sent_json[b:]
                    )
                )
                assert not deleted_subdir.exists()
                err_msg = [m for m in channel.sent_json[before:] if m.get("type") == "fs_error"][-1]
                assert err_msg["code"] == "io_error"
                assert {"Transfers", "Desktop"}.issubset({r["label"] for r in err_msg["roots"]})
            finally:
                channel.emit_close()

        asyncio.run(_run())
