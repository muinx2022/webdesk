"""Unit tests for HostConfig, coordinate mapping, JS->VK table, and Win32InputInjector."""

from __future__ import annotations

import ctypes
from pathlib import Path

import pytest

from host_agent.config import HostConfig, format_desk_id, generate_desk_id
from host_agent.input_win32 import (
    INPUT,
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    JS_CODE_TO_VK,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_HWHEEL,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MIDDLEDOWN,
    MOUSEEVENTF_MOVE,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_VIRTUALDESK,
    MOUSEEVENTF_WHEEL,
    MOUSEEVENTF_XDOWN,
    VK_LCONTROL,
    VK_RETURN,
    VK_TAB,
    VK_V,
    XBUTTON1,
    Win32InputInjector,
    normalized_to_virtual_desktop,
)


class TestHostConfig:
    def test_generate_and_format_desk_id(self) -> None:
        ids = {generate_desk_id() for _ in range(100)}
        assert len(ids) >= 95
        for did in ids:
            assert len(did) == 9
            assert did.isdigit()
            assert 100_000_000 <= int(did) <= 999_999_999

        assert format_desk_id("482915307") == "482 915 307"
        assert format_desk_id("482-915-307") == "482 915 307"
        with pytest.raises(ValueError):
            format_desk_id("12345")

    def test_persistence_and_pbkdf2_password(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "nested" / "host_config.json"
        cfg1 = HostConfig.load(cfg_path)
        assert cfg_path.is_file()
        assert len(cfg1.desk_id) == 9
        assert cfg1.server_url == "ws://localhost:17890/ws"
        assert cfg1.password_enabled is False
        assert cfg1.verify_password("anything") is False

        cfg1.server_url = "wss://desk.example.com/ws"
        cfg1.set_password("Sup3rS3cret!")
        assert cfg1.password_enabled is True
        assert cfg1.password_salt != ""
        assert cfg1.password_hash != ""
        assert cfg1.verify_password("Sup3rS3cret!") is True
        assert cfg1.verify_password("wrong") is False
        assert cfg1.verify_password("") is False
        cfg1.save()

        cfg2 = HostConfig.load(cfg_path)
        assert cfg2.desk_id == cfg1.desk_id
        assert cfg2.server_url == "wss://desk.example.com/ws"
        assert cfg2.password_enabled is True
        assert cfg2.verify_password("Sup3rS3cret!") is True
        assert cfg2.verify_password("wrong") is False

        cfg2.clear_password()
        cfg2.save()
        cfg3 = HostConfig.load(cfg_path)
        assert cfg3.password_enabled is False
        assert cfg3.password_salt == ""
        assert cfg3.password_hash == ""
        assert cfg3.token_secret == ""
        assert cfg3.verify_password("Sup3rS3cret!") is False

    def test_auth_token_issue_verify_upgrade_and_invalidation(self, tmp_path: Path) -> None:
        import json

        cfg_path = tmp_path / "legacy_config.json"
        cfg = HostConfig.load(cfg_path)
        assert cfg.issue_auth_token() is None
        assert cfg.verify_auth_token("a" * 64) is False

        # Enable password and persist, then simulate a legacy config missing token_secret.
        cfg.set_password("LegacyPass123")
        cfg.save()
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        raw.pop("token_secret", None)
        cfg_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

        upgraded = HostConfig.load(cfg_path)
        assert len(upgraded.token_secret) == 64
        persisted_after = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert persisted_after["token_secret"] == upgraded.token_secret

        tok1 = upgraded.issue_auth_token()
        assert tok1 is not None and len(tok1) == 64
        assert upgraded.verify_auth_token(tok1) is True
        assert upgraded.verify_auth_token(tok1.upper()) is True
        assert upgraded.verify_auth_token("0" * 64) is False
        assert upgraded.verify_auth_token("too-short") is False

        # Changing password rotates token_secret and immediately revokes old token.
        upgraded.set_password("NewPass456")
        assert upgraded.verify_auth_token(tok1) is False
        tok2 = upgraded.issue_auth_token()
        assert tok2 is not None and tok2 != tok1
        assert upgraded.verify_auth_token(tok2) is True

        # Clearing password wipes token_secret and rejects all tokens.
        upgraded.clear_password()
        assert upgraded.token_secret == ""
        assert upgraded.issue_auth_token() is None
        assert upgraded.verify_auth_token(tok2) is False

        # auto_load=False with password_enabled=True and empty token_secret auto-generates secret.
        direct = HostConfig(
            auto_load=False,
            password_enabled=True,
            password_salt=cfg.password_salt,
            password_hash=cfg.password_hash,
            token_secret="",
        )
        assert len(direct.token_secret) == 64
        tok_direct = direct.issue_auth_token()
        assert tok_direct is not None and direct.verify_auth_token(tok_direct) is True

    def test_device_alias_persistence_sanitization_and_effective_hostname(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import socket

        cfg_path = tmp_path / "alias_config.json"
        cfg = HostConfig.load(cfg_path)
        assert cfg.device_alias == ""
        monkeypatch.setattr(socket, "gethostname", lambda: "OS-PC-123")
        assert cfg.effective_hostname == "OS-PC-123"

        cfg.device_alias = "  nuc   onyx \x00\n "
        # Save via helper semantics / direct reload after init sanitization
        cfg2 = HostConfig(config_path=cfg_path, auto_load=False, device_alias="  nuc   onyx \x00\n ")
        assert cfg2.device_alias == "nuc onyx"
        assert cfg2.effective_hostname == "nuc onyx"
        cfg2.save()

        reloaded = HostConfig.load(cfg_path)
        assert reloaded.device_alias == "nuc onyx"
        assert reloaded.effective_hostname == "nuc onyx"

        # 64-character clamp on load
        long_alias = "A" * 100
        cfg3 = HostConfig(config_path=cfg_path, auto_load=False, device_alias=long_alias)
        assert len(cfg3.device_alias) == 64
        cfg3.save()
        assert len(HostConfig.load(cfg_path).device_alias) == 64

        # Empty alias falls back to OS hostname
        cfg3.device_alias = ""
        cfg3.save()
        assert HostConfig.load(cfg_path).effective_hostname == "OS-PC-123"


class TestCoordinateMapping:
    def test_single_monitor_1080p_and_clamping(self) -> None:
        mon = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        virt = {"left": 0, "top": 0, "width": 1920, "height": 1080}

        assert normalized_to_virtual_desktop(0.0, 0.0, mon, virt) == (0, 0)
        assert normalized_to_virtual_desktop(1.0, 1.0, mon, virt) == (65535, 65535)
        assert normalized_to_virtual_desktop(-0.5, 2.5, mon, virt) == (0, 65535)
        assert normalized_to_virtual_desktop(float("nan"), 0.5, mon, virt)[0] == 0

        cx, cy = normalized_to_virtual_desktop(0.5, 0.5, mon, virt)
        assert 32767 <= cx <= 32768
        assert 32767 <= cy <= 32768

    def test_high_dpi_4k_monitor(self) -> None:
        mon = {"left": 0, "top": 0, "width": 3840, "height": 2160}
        virt = {"left": 0, "top": 0, "width": 3840, "height": 2160}

        assert normalized_to_virtual_desktop(0.0, 0.0, mon, virt) == (0, 0)
        assert normalized_to_virtual_desktop(1.0, 1.0, mon, virt) == (65535, 65535)
        qx, qy = normalized_to_virtual_desktop(0.25, 0.75, mon, virt)
        assert 16380 <= qx <= 16388
        assert 49148 <= qy <= 49156

    def test_offset_multi_monitor_virtual_desktop(self) -> None:
        # Secondary monitor on the right of a 2x1920 horizontal setup
        right_mon = {"left": 1920, "top": 0, "width": 1920, "height": 1080}
        virt_right = {"left": 0, "top": 0, "width": 3840, "height": 1080}

        rx0, ry0 = normalized_to_virtual_desktop(0.0, 0.0, right_mon, virt_right)
        assert 32768 <= rx0 <= 32785
        assert ry0 == 0
        assert normalized_to_virtual_desktop(1.0, 1.0, right_mon, virt_right) == (65535, 65535)

        # Primary monitor at (0, 0) when another monitor sits at negative X and negative Y
        primary_mon = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        virt_neg = {"left": -1920, "top": -1080, "width": 3840, "height": 2160}
        px0, py0 = normalized_to_virtual_desktop(0.0, 0.0, primary_mon, virt_neg)
        assert 32768 <= px0 <= 32785
        assert 32768 <= py0 <= 32785
        assert normalized_to_virtual_desktop(1.0, 1.0, primary_mon, virt_neg) == (65535, 65535)


class TestKeyboardTable:
    def test_js_code_to_vk_completeness_and_extended_flags(self) -> None:
        for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            assert JS_CODE_TO_VK[f"Key{ch}"] == (ord(ch), False)
        for d in range(10):
            assert JS_CODE_TO_VK[f"Digit{d}"] == (0x30 + d, False)
            assert JS_CODE_TO_VK[f"Numpad{d}"] == (0x60 + d, False)
        for f in range(1, 13):
            assert JS_CODE_TO_VK[f"F{f}"] == (0x6F + f, False)

        extended_expected = [
            "ArrowUp",
            "ArrowDown",
            "ArrowLeft",
            "ArrowRight",
            "Insert",
            "Delete",
            "Home",
            "End",
            "PageUp",
            "PageDown",
            "NumpadEnter",
            "NumpadDivide",
            "MetaLeft",
            "MetaRight",
            "ControlRight",
            "AltRight",
            "PrintScreen",
        ]
        for code in extended_expected:
            vk, is_ext = JS_CODE_TO_VK[code]
            assert isinstance(vk, int) and vk > 0
            assert is_ext is True, f"{code} should be marked extended"

        for code in ("Enter", "Escape", "Backspace", "Tab", "Space", "ShiftLeft", "ShiftRight", "ControlLeft", "AltLeft", "CapsLock"):
            assert code in JS_CODE_TO_VK
            assert JS_CODE_TO_VK[code][1] is False

        for punct in ("Minus", "Equal", "BracketLeft", "BracketRight", "Backslash", "Semicolon", "Quote", "Backquote", "Comma", "Period", "Slash"):
            assert punct in JS_CODE_TO_VK


class TestWin32InputInjector:
    @staticmethod
    def _make_injector() -> tuple[Win32InputInjector, list[INPUT]]:
        sent: list[INPUT] = []

        def fake_send(inputs: list[INPUT]) -> int:
            sent.extend(inputs)
            return len(inputs)

        injector = Win32InputInjector(
            monitor_rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            virtual_rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            send_input_fn=fake_send,
        )
        return injector, sent

    def test_struct_alignment_64bit(self) -> None:
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            assert ctypes.sizeof(INPUT) == 40

    def test_mouse_move_click_and_wheel(self) -> None:
        injector, sent = self._make_injector()

        injector.mouse_move(0.5, 0.5)
        assert len(sent) == 1
        assert sent[0].type == INPUT_MOUSE
        assert sent[0].mi.dwFlags == (MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK)
        assert 32767 <= sent[0].mi.dx <= 32768

        sent.clear()
        injector.mouse_down("left", 0.0, 0.0)
        assert "left" in injector.pressed_buttons
        assert sent[0].mi.dwFlags == (
            MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        )
        injector.mouse_up("left", 0.0, 0.0)
        assert "left" not in injector.pressed_buttons
        assert sent[1].mi.dwFlags & MOUSEEVENTF_LEFTUP

        sent.clear()
        injector.mouse_down("right")
        injector.mouse_down(1)  # middle
        injector.mouse_down(3)  # x1
        assert injector.pressed_buttons == {"right", "middle", "x1"}
        assert sent[0].mi.dwFlags == MOUSEEVENTF_RIGHTDOWN
        assert sent[1].mi.dwFlags == MOUSEEVENTF_MIDDLEDOWN
        assert sent[2].mi.dwFlags == MOUSEEVENTF_XDOWN
        assert sent[2].mi.mouseData == XBUTTON1

        sent.clear()
        injector.mouse_wheel(0, 120)
        injector.mouse_wheel(0, -120)
        injector.mouse_wheel(60, 0)
        assert sent[0].mi.dwFlags == MOUSEEVENTF_WHEEL
        assert sent[0].mi.mouseData == 120
        assert ctypes.c_int32(sent[0].mi.mouseData).value == 120
        assert sent[1].mi.dwFlags == MOUSEEVENTF_WHEEL
        assert sent[1].mi.mouseData == ctypes.c_uint32(-120).value
        assert ctypes.c_int32(sent[1].mi.mouseData).value == -120
        assert sent[2].mi.dwFlags == MOUSEEVENTF_HWHEEL
        assert ctypes.c_int32(sent[2].mi.mouseData).value == 60

        sent.clear()
        injector.handle_event({"type": "wheel", "dx": 0, "dy": 120})
        injector.handle_event({"type": "wheel", "dx": 0, "dy": -120})
        assert len(sent) == 2
        assert sent[0].mi.dwFlags == MOUSEEVENTF_WHEEL
        assert sent[0].mi.mouseData == 120
        assert sent[1].mi.dwFlags == MOUSEEVENTF_WHEEL
        assert sent[1].mi.mouseData == ctypes.c_uint32(-120).value

    def test_keyboard_special_keys_and_release_all(self) -> None:
        injector, sent = self._make_injector()

        assert injector.key_down("KeyA") is True
        assert 0x41 in injector.pressed_keys
        assert sent[-1].type == INPUT_KEYBOARD
        assert sent[-1].ki.wVk == 0x41
        assert sent[-1].ki.dwFlags == 0

        assert injector.key_up("KeyA") is True
        assert 0x41 not in injector.pressed_keys
        assert sent[-1].ki.dwFlags == KEYEVENTF_KEYUP

        assert injector.key_down("ArrowUp") is True
        assert sent[-1].ki.dwFlags == KEYEVENTF_EXTENDEDKEY
        assert injector.key_down("ControlLeft") is True
        assert injector.mouse_down("right", 0.2, 0.2) == 1
        assert injector.mouse_down("left", 0.2, 0.2) == 1

        sent.clear()
        injector.release_all()
        assert injector.pressed_keys == set()
        assert injector.pressed_buttons == set()

        released_vks = {
            inp.ki.wVk: inp.ki.dwFlags
            for inp in sent
            if inp.type == INPUT_KEYBOARD
        }
        assert released_vks[0x26] == (KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)
        assert released_vks[0xA2] == KEYEVENTF_KEYUP

        mouse_up_flags = [inp.mi.dwFlags for inp in sent if inp.type == INPUT_MOUSE]
        assert set(mouse_up_flags) == {MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP}

        # Special shortcuts & event dispatcher
        sent.clear()
        assert injector.special_key("win") is True
        assert len(sent) == 2
        assert sent[0].ki.wVk == 0x5B
        assert sent[0].ki.dwFlags == KEYEVENTF_EXTENDEDKEY
        assert sent[1].ki.dwFlags == (KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)

        sent.clear()
        assert injector.special_key("alt_tab") is True
        assert len(sent) == 4
        assert injector.special_key("task_manager") is True
        assert injector.special_key("show_desktop") is True
        assert injector.special_key("unknown_shortcut") is False

        sent.clear()
        injector.handle_event({"type": "mouse_move", "x": 1.0, "y": 0.0})
        injector.handle_event({"type": "key_down", "code": "NumpadEnter"})
        injector.handle_event({"type": "release_all"})
        assert injector.pressed_keys == set()
        assert any(inp.type == INPUT_KEYBOARD and inp.ki.wVk == 0x0D and (inp.ki.dwFlags & KEYEVENTF_EXTENDEDKEY) for inp in sent)

    def test_unicode_type_text_and_handle_event(self) -> None:
        injector, sent = self._make_injector()

        count = injector.type_text("Xin chào!\n\t123")
        assert count == len(sent)
        # 14 characters ("Xin chào!\n\t123") -> 28 INPUT events (down + up each)
        assert count == 28

        # Vietnamese 'à' (U+00E0) should be sent as KEYEVENTF_UNICODE with wVk=0, wScan=0x00E0
        unicode_downs = [
            inp.ki.wScan
            for inp in sent
            if inp.type == INPUT_KEYBOARD and inp.ki.dwFlags == KEYEVENTF_UNICODE
        ]
        unicode_ups = [
            inp.ki.wScan
            for inp in sent
            if inp.type == INPUT_KEYBOARD and inp.ki.dwFlags == (KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
        ]
        assert ord("à") in unicode_downs
        assert ord("à") in unicode_ups
        assert all(
            inp.ki.wVk == 0
            for inp in sent
            if inp.type == INPUT_KEYBOARD and (inp.ki.dwFlags & KEYEVENTF_UNICODE)
        )

        # '\n' -> VK_RETURN down+up, '\t' -> VK_TAB down+up
        vk_downs = [
            inp.ki.wVk
            for inp in sent
            if inp.type == INPUT_KEYBOARD and inp.ki.dwFlags == 0
        ]
        assert VK_RETURN in vk_downs
        assert VK_TAB in vk_downs

        sent.clear()
        injector.handle_event({"type": "type_text", "text": "Tiếng Việt"})
        assert len(sent) == len("Tiếng Việt") * 2
        scans = [
            inp.ki.wScan
            for inp in sent
            if inp.type == INPUT_KEYBOARD and inp.ki.dwFlags == KEYEVENTF_UNICODE
        ]
        assert scans == [ord(ch) for ch in "Tiếng Việt"]

    def test_paste_text_clipboard_fallback_and_blocked_flag(self) -> None:
        sent: list[INPUT] = []
        clipboard_calls: list[str] = []

        # 1. Successful clipboard setter -> Ctrl+V (4 INPUT events)
        injector = Win32InputInjector(
            monitor_rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            virtual_rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            send_input_fn=lambda arr: sent.extend(arr) or len(arr),
            clipboard_setter=lambda text: clipboard_calls.append(text) or True,
        )
        dispatched = injector.paste_text("Xin chào")
        assert dispatched == 4
        assert injector.last_send_blocked is False
        assert clipboard_calls == ["Xin chào"]
        assert [(inp.ki.wVk, inp.ki.dwFlags) for inp in sent] == [
            (VK_LCONTROL, 0),
            (VK_V, 0),
            (VK_V, KEYEVENTF_KEYUP),
            (VK_LCONTROL, KEYEVENTF_KEYUP),
        ]

        # 2. handle_event({"type": "paste_text", ...})
        sent.clear()
        clipboard_calls.clear()
        injector.handle_event({"type": "paste_text", "text": "Dán nhanh"})
        assert clipboard_calls == ["Dán nhanh"]
        assert len(sent) == 4

        # 3. Failed clipboard setter -> falls back to type_text Unicode events
        sent.clear()
        injector_fallback = Win32InputInjector(
            monitor_rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            virtual_rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            send_input_fn=lambda arr: sent.extend(arr) or len(arr),
            clipboard_setter=lambda _text: False,
        )
        fb_count = injector_fallback.paste_text("AB")
        assert fb_count == 4
        assert [inp.ki.wScan for inp in sent if inp.ki.dwFlags == KEYEVENTF_UNICODE] == [
            ord("A"),
            ord("B"),
        ]

        # 4. UIPI / blocked SendInput (returns 0) sets last_send_blocked = True
        blocked_injector = Win32InputInjector(
            monitor_rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            virtual_rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            send_input_fn=lambda _arr: 0,
            clipboard_setter=lambda _text: True,
        )
        assert blocked_injector.paste_text("Blocked") == 0
        assert blocked_injector.last_send_blocked is True
