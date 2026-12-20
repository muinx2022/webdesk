"""Smoke tests for ScreenVideoTrack, signaling helpers, and aiortc loopback."""

from __future__ import annotations

import asyncio
import fractions
import gc
import hashlib
import json
import threading
import warnings
from pathlib import Path
from typing import Any

import av
import numpy as np
import pytest
from aiortc import RTCPeerConnection, RTCSessionDescription

from host_agent.capture import (
    _SHARED_GRABBERS,
    QUALITY_PRESETS,
    ScreenVideoTrack,
    _SharedMonitorGrabber,
    compute_target_size,
    configure_high_bitrate_codecs,
)
from host_agent.config import HostConfig
from host_agent.file_transfer import FILE_CHUNK_SIZE, attach_file_channel
from host_agent.input_win32 import INPUT, Win32InputInjector
from host_agent.rtc_host import (
    DEFAULT_MAX_SESSIONS,
    ICE_CACHE_TTL,
    RTCHostAgent,
    _apply_sender_quality,
    _inject_video_bandwidth_sdp,
    attach_control_channel,
    default_max_sessions,
    derive_ice_config_url,
    derive_viewer_url,
    is_local_signaling_url,
    normalize_signaling_url,
    parse_ice_candidate,
)


class TestCaptureAndHelpers:
    def test_derive_ice_config_url_and_candidate_parsing(self) -> None:
        assert derive_ice_config_url("ws://localhost:8000/ws") == "http://localhost:8000/api/ice-config"
        assert derive_ice_config_url("wss://desk.example.com/ws") == "https://desk.example.com/api/ice-config"
        assert derive_ice_config_url("wss://desk.example.com/sub/ws") == "https://desk.example.com/sub/api/ice-config"

        ok_end, cand_end = parse_ice_candidate(None)
        assert ok_end is True and cand_end is None

        ok_empty, cand_empty = parse_ice_candidate({"candidate": "", "sdpMid": "0", "sdpMLineIndex": 0})
        assert ok_empty is True and cand_empty is None

        ok_cand, cand = parse_ice_candidate(
            {
                "candidate": "candidate:842163049 1 udp 2122260223 127.0.0.1 54321 typ host generation 0",
                "sdpMid": "0",
                "sdpMLineIndex": 0,
            }
        )
        assert ok_cand is True
        assert cand is not None
        assert cand.foundation == "842163049"
        assert cand.ip == "127.0.0.1"
        assert cand.port == 54321
        assert cand.sdpMid == "0"
        assert cand.sdpMLineIndex == 0

    def test_high_bitrate_codecs_and_sdp_bandwidth_injection(self) -> None:
        import aiortc.codecs.h264 as h264
        import aiortc.codecs.vpx as vpx
        import aiortc.rtcrtpsender as rtcrtpsender
        import aiortc.rtp as rtp

        configure_high_bitrate_codecs()
        assert rtp.RTP_HISTORY_SIZE >= 2048
        assert rtcrtpsender.RTP_HISTORY_SIZE >= 2048
        assert h264.MIN_BITRATE == 1_000_000
        assert h264.DEFAULT_BITRATE >= 10_000_000
        assert h264.MAX_BITRATE >= 28_000_000
        assert h264.PACKET_MAX == 1200
        assert vpx.MIN_BITRATE >= 1_500_000
        assert vpx.DEFAULT_BITRATE >= 8_000_000
        assert vpx.MAX_BITRATE >= 20_000_000
        assert vpx.PACKET_MAX == 1200
        assert getattr(h264.H264Encoder, "_webdesk_patched", False) is True
        assert getattr(vpx.Vp8Encoder, "_webdesk_patched", False) is True

        assert QUALITY_PRESETS["ultra"] == {
            "max_width": 3840,
            "fps": 24,
            "bitrate": 16_000_000,
        }
        assert QUALITY_PRESETS["high"] == {
            "max_width": 2560,
            "fps": 30,
            "bitrate": 12_000_000,
        }

        sample_sdp = (
            "v=0\r\n"
            "o=- 1 2 IN IP4 127.0.0.1\r\n"
            "s=-\r\n"
            "t=0 0\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 97\r\n"
            "c=IN IP4 0.0.0.0\r\n"
            "a=sendonly\r\n"
            "m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"
            "c=IN IP4 0.0.0.0\r\n"
        )
        patched = _inject_video_bandwidth_sdp(sample_sdp, 16000)
        lines = patched.splitlines()
        video_c_idx = lines.index("c=IN IP4 0.0.0.0")
        assert lines[video_c_idx + 1] == "b=AS:16000"
        assert patched.count("b=AS:") == 1
        # Calling again does not duplicate b=AS:
        assert _inject_video_bandwidth_sdp(patched, 16000) == patched

    def test_h264_encoder_crf_remb_floor_and_quality_switch(self, monkeypatch) -> None:
        import aiortc.codecs.h264 as h264

        configure_high_bitrate_codecs()
        # Calling configure_high_bitrate_codecs twice must remain idempotent.
        configure_high_bitrate_codecs()

        real_create = av.CodecContext.create
        captured_options: list[dict[str, str]] = []

        class _CodecSpy:
            def __init__(self, inner: Any) -> None:
                object.__setattr__(self, "_inner", inner)

            def __getattr__(self, name: str) -> Any:
                return getattr(object.__getattribute__(self, "_inner"), name)

            def __setattr__(self, name: str, value: Any) -> None:
                if name == "options":
                    captured_options.append(dict(value))
                setattr(object.__getattribute__(self, "_inner"), name, value)

        monkeypatch.setattr(av.CodecContext, "create", lambda *a, **kw: _CodecSpy(real_create(*a, **kw)))

        track = ScreenVideoTrack()
        try:
            assert track.quality == "high"
            enc = h264.H264Encoder()
            settings_high = track.encoder_settings()
            enc.apply_webdesk_profile(settings_high)

            bgra = np.full((360, 640, 4), 240, dtype=np.uint8)
            bgra[:, :, 3] = 255
            bgra[60:80, 40:600, :3] = 20
            frame = av.VideoFrame.from_ndarray(bgra, format="bgra").reformat(
                format="yuv420p",
                dst_colorspace=av.video.reformatter.Colorspace.ITU709,
            )
            frame.pts = 0
            frame.time_base = fractions.Fraction(1, 90000)

            # Encode frame 0 on "high" before any REMB estimate arrives.
            payloads, _ts = enc.encode(frame, force_keyframe=True)
            assert payloads
            assert enc.codec is not None
            assert len(captured_options) == 1
            assert captured_options[-1]["preset"] == "superfast"
            assert "level" not in captured_options[-1]
            assert captured_options[-1]["crf"] == str(settings_high["crf"])
            assert captured_options[-1]["maxrate"] == f"{settings_high['bitrate'] // 1000}k"
            assert captured_options[-1]["bufsize"] == f"{settings_high['bitrate'] // 1000}k"
            assert (
                captured_options[-1]["x264-params"]
                == "keyint=300:min-keyint=30:scenecut=0:repeat-headers=1"
            )
            assert enc.codec.colorspace == 1

            # Lossless idle Chrome REMB drop (no congestion): clamp to 80% of nominal (9.6 Mbps)
            # and do NOT reset/recreate the active codec.
            enc.target_bitrate = 400_000
            assert enc.target_bitrate == 9_600_000
            frame.pts = 3000
            payloads_after_remb, _ts = enc.encode(frame, force_keyframe=False)
            assert payloads_after_remb
            assert len(captured_options) == 1

            # Real congestion (packet loss / NACKs): allow dropping down to preset min_bitrate (4 Mbps).
            enc._webdesk_has_congestion = lambda: True
            enc.target_bitrate = 400_000
            assert enc.target_bitrate == 4_000_000
            assert enc.target_bitrate == settings_high["min_bitrate"]
            frame.pts = 6000
            payloads_congested, _ts = enc.encode(frame, force_keyframe=False)
            assert payloads_congested
            enc._webdesk_has_congestion = None

            # Switch low -> high -> ultra without ZeroDivisionError (codec.bit_rate may be 0 in CRF mode).
            for idx, preset in enumerate(("low", "high", "ultra"), start=3):
                track.set_quality(preset)
                cfg = track.encoder_settings()
                enc.apply_webdesk_profile(cfg)
                frame.pts = idx * 3000
                out, _ts = enc.encode(frame, force_keyframe=False)
                assert out
                assert enc.codec is not None
                assert captured_options[-1]["preset"] == "superfast"
                assert captured_options[-1]["crf"] == str(cfg["crf"])
                assert enc.codec.colorspace == 1
        finally:
            track.stop()

    def test_vp8_encoder_crisp_options_no_unused_partitions_warning(self, monkeypatch) -> None:
        import aiortc.codecs.vpx as vpx

        configure_high_bitrate_codecs()

        real_create = av.CodecContext.create
        captured_options: list[dict[str, str]] = []

        class _CodecSpy:
            def __init__(self, inner: Any) -> None:
                object.__setattr__(self, "_inner", inner)

            def __getattr__(self, name: str) -> Any:
                return getattr(object.__getattribute__(self, "_inner"), name)

            def __setattr__(self, name: str, value: Any) -> None:
                if name == "options":
                    captured_options.append(dict(value))
                setattr(object.__getattribute__(self, "_inner"), name, value)

        monkeypatch.setattr(av.CodecContext, "create", lambda *a, **kw: _CodecSpy(real_create(*a, **kw)))

        enc = vpx.Vp8Encoder()
        enc.apply_webdesk_profile(
            {
                "bitrate": 12_000_000,
                "min_bitrate": 6_000_000,
                "max_bitrate": 14_000_000,
                "vpx_qmax": 30,
            }
        )
        # Lossless idle REMB clamps to 80% of nominal (9.6 Mbps).
        enc.target_bitrate = 400_000
        assert enc.target_bitrate == 9_600_000
        # Under congestion, REMB drops down to min_bitrate (6 Mbps).
        enc._webdesk_has_congestion = lambda: True
        enc.target_bitrate = 400_000
        assert enc.target_bitrate == 6_000_000
        enc._webdesk_has_congestion = None

        arr = np.full((240, 320, 4), 220, dtype=np.uint8)
        arr[:, :, 3] = 255
        arr[40:60, 20:300, :3] = 10
        frame = av.VideoFrame.from_ndarray(arr, format="bgra").reformat(
            format="yuv420p",
            dst_colorspace=av.video.reformatter.Colorspace.ITU709,
        )
        frame.pts = 0
        frame.time_base = fractions.Fraction(1, 90000)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            payloads, _ts = enc.encode(frame, force_keyframe=True)

        assert payloads
        assert enc.codec is not None
        assert enc.codec.colorspace == 1
        assert captured_options
        assert captured_options[-1]["noise-sensitivity"] == "0"
        assert "partitions" not in captured_options[-1]
        assert not [
            w for w in caught if "UnusedOptionWarning" in type(w.message).__name__ or "partitions" in str(w.message)
        ]

    def test_default_quality_is_high(self, tmp_path) -> None:
        from host_agent.main import build_parser

        args = build_parser().parse_args([])
        assert args.quality == "high"

        cfg = HostConfig.load(tmp_path / "host_config.json")
        agent = RTCHostAgent(cfg)
        assert agent.quality == "high"

    def test_control_channel_sends_rate_limited_uipi_warning(self, caplog) -> None:
        class _FakeTrack:
            def screen_info(self) -> dict[str, Any]:
                return {"width": 1920, "height": 1080, "fps": 24, "bitrate": 6_000_000, "preset": "balanced"}

        class _FakeChannel:
            def __init__(self) -> None:
                self.readyState = "open"
                self.sent: list[str] = []
                self.handlers: dict[str, Any] = {}

            def on(self, event: str):
                def decorator(fn):
                    self.handlers[event] = fn
                    return fn
                return decorator

            def send(self, text: str) -> None:
                self.sent.append(text)

        injector = Win32InputInjector(
            monitor_rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            virtual_rect={"left": 0, "top": 0, "width": 1920, "height": 1080},
            send_input_fn=lambda _arr: 0,
            clipboard_setter=lambda _text: True,
        )
        channel = _FakeChannel()
        attach_control_channel(channel, _FakeTrack(), injector)  # type: ignore[arg-type]

        secret_text = "MatKhauBiMat123!"
        with caplog.at_level("INFO"):
            channel.handlers["message"](json.dumps({"type": "paste_text", "text": secret_text}))
            channel.handlers["message"](json.dumps({"type": "type_text", "text": secret_text}))

        # Privacy check: never log actual text content
        assert secret_text not in caplog.text
        assert f"Received paste_text ({len(secret_text)} chars)" in caplog.text
        assert f"Received type_text ({len(secret_text)} chars)" in caplog.text

        # Rate-limited UIPI warning sent once within 5 seconds
        decoded = [json.loads(item) for item in channel.sent]
        warnings = [m for m in decoded if m.get("type") == "input_warning"]
        assert len(warnings) == 1
        assert warnings[0]["code"] == "uipi_blocked"

    def test_screen_video_track_frames_and_live_quality_switch(self) -> None:
        async def _run() -> None:
            track = ScreenVideoTrack(quality="balanced")
            try:
                assert track.monitor_rect["width"] > 0
                assert track.monitor_rect["height"] > 0

                frame1 = await asyncio.wait_for(track.recv(), timeout=5.0)
                assert frame1.format.name == "yuv420p"
                assert frame1.width % 2 == 0
                assert frame1.height % 2 == 0
                assert frame1.width <= QUALITY_PRESETS["balanced"]["max_width"]
                assert frame1.pts == 0
                assert frame1.time_base == fractions.Fraction(1, 90000)

                info_low = track.set_quality("low")
                assert info_low["preset"] == "low"
                assert info_low["fps"] == 15
                frame2 = await asyncio.wait_for(track.recv(), timeout=5.0)
                assert frame2.format.name == "yuv420p"
                assert frame2.width % 2 == 0 and frame2.height % 2 == 0
                assert frame2.pts > frame1.pts

                info_high = track.set_quality("high")
                assert info_high["preset"] == "high"
                assert info_high["fps"] == 30
                frame3 = await asyncio.wait_for(track.recv(), timeout=5.0)
                assert frame3.format.name == "yuv420p"
                assert frame3.width <= QUALITY_PRESETS["high"]["max_width"]
                assert frame3.width % 2 == 0 and frame3.height % 2 == 0
                assert frame3.pts > frame2.pts

                info_ultra = track.set_quality("ultra")
                assert info_ultra["preset"] == "ultra"
                assert info_ultra["fps"] == 24
                assert info_ultra["bitrate"] == 16_000_000
                assert track.bitrate == 16_000_000
                frame4 = await asyncio.wait_for(track.recv(), timeout=5.0)
                assert frame4.format.name == "yuv420p"
                assert frame4.width <= QUALITY_PRESETS["ultra"]["max_width"]
                assert frame4.width % 2 == 0 and frame4.height % 2 == 0
                assert frame4.pts > frame3.pts
            finally:
                track.stop()

        asyncio.run(_run())

    def test_shared_monitor_grabber_refcount_and_independent_quality(self) -> None:
        async def _run() -> None:
            track_pc = ScreenVideoTrack(quality="high", monitor_index=1)
            track_phone = ScreenVideoTrack(quality="low", monitor_index=1)
            try:
                grabber = track_pc._grabber
                assert grabber is not None
                assert track_phone._grabber is grabber
                assert _SHARED_GRABBERS.get(1) is grabber
                assert grabber.refcount == 2

                frame_pc, frame_phone = await asyncio.wait_for(
                    asyncio.gather(track_pc.recv(), track_phone.recv()),
                    timeout=5.0,
                )
                mon_w = track_pc.monitor_rect["width"]
                mon_h = track_pc.monitor_rect["height"]
                expected_pc = compute_target_size(mon_w, mon_h, QUALITY_PRESETS["high"]["max_width"])
                expected_phone = compute_target_size(mon_w, mon_h, QUALITY_PRESETS["low"]["max_width"])

                assert frame_pc.format.name == "yuv420p"
                assert frame_phone.format.name == "yuv420p"
                assert (frame_pc.width, frame_pc.height) == expected_pc
                assert (frame_phone.width, frame_phone.height) == expected_phone
                assert frame_phone.width <= QUALITY_PRESETS["low"]["max_width"]
                if mon_w > QUALITY_PRESETS["low"]["max_width"]:
                    assert frame_pc.width > frame_phone.width

                # Stopping one track keeps the shared grabber alive for the other.
                track_phone.stop()
                assert grabber.refcount == 1
                assert _SHARED_GRABBERS.get(1) is grabber

                frame_pc_next = await asyncio.wait_for(track_pc.recv(), timeout=5.0)
                assert frame_pc_next.format.name == "yuv420p"
                assert frame_pc_next.pts > frame_pc.pts

                # Stopping the final track closes and removes the shared grabber.
                track_pc.stop()
                track_pc.stop()  # idempotent
                assert grabber.refcount == 0
                assert 1 not in _SHARED_GRABBERS
            finally:
                track_phone.stop()
                track_pc.stop()

        asyncio.run(_run())

    def test_cancelled_shared_grab_never_leaks_unretrieved_exception(self) -> None:
        from aiortc.mediastreams import MediaStreamError

        async def _run() -> None:
            loop = asyncio.get_running_loop()
            loop_errors: list[dict[str, Any]] = []
            prev_handler = loop.get_exception_handler()
            loop.set_exception_handler(lambda _lp, ctx: loop_errors.append(ctx))

            grabber = _SharedMonitorGrabber(1)
            started = threading.Event()
            release = threading.Event()

            def _failing_grab() -> np.ndarray:
                started.set()
                release.wait(timeout=3.0)
                raise MediaStreamError("simulated grab failure")

            grabber._grab_worker = _failing_grab  # type: ignore[method-assign]
            try:
                task = asyncio.create_task(grabber.grab_bgra_async())
                while not started.is_set():
                    await asyncio.sleep(0.01)

                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                release.set()
                await asyncio.sleep(0.05)
                gc.collect()
                await asyncio.sleep(0.05)

                assert not [
                    ctx
                    for ctx in loop_errors
                    if "never retrieved" in str(ctx.get("message", "")).lower()
                ]
                assert loop_errors == []
            finally:
                release.set()
                grabber.close()
                loop.set_exception_handler(prev_handler)

        asyncio.run(_run())


class TestWebRTCLoopback:
    def test_host_viewer_loopback_media_and_datachannel(self) -> None:
        async def _run() -> None:
            sent_inputs: list[INPUT] = []
            track = ScreenVideoTrack(quality="balanced")
            injector = Win32InputInjector(
                monitor_rect=track.monitor_rect,
                virtual_rect=track.virtual_rect,
                send_input_fn=lambda arr: sent_inputs.extend(arr) or len(arr),
            )

            host_pc = RTCPeerConnection()
            viewer_pc = RTCPeerConnection()

            received_messages: list[dict[str, Any]] = []
            screen_info_initial = asyncio.Event()
            screen_info_low = asyncio.Event()
            viewer_video_track_fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

            @host_pc.on("datachannel")
            def on_host_datachannel(channel: Any) -> None:
                if channel.label == "control":
                    attach_control_channel(channel, track, injector, pc=host_pc)

            @viewer_pc.on("track")
            def on_viewer_track(remote_track: Any) -> None:
                if remote_track.kind == "video" and not viewer_video_track_fut.done():
                    viewer_video_track_fut.set_result(remote_track)

            try:
                host_pc.addTrack(track)
                _apply_sender_quality(host_pc, track)
                viewer_pc.addTransceiver("video", direction="recvonly")
                viewer_dc = viewer_pc.createDataChannel("control")
                dc_open = asyncio.Event()

                @viewer_dc.on("open")
                def on_viewer_dc_open() -> None:
                    dc_open.set()

                @viewer_dc.on("message")
                def on_viewer_dc_message(msg: str | bytes) -> None:
                    data = json.loads(msg.decode("utf-8") if isinstance(msg, bytes) else msg)
                    received_messages.append(data)
                    if data.get("type") == "screen_info":
                        if data.get("preset") == "balanced":
                            screen_info_initial.set()
                        elif data.get("preset") == "low":
                            screen_info_low.set()

                # SDP Offer / Answer exchange (aiortc embeds gathered candidates in localDescription)
                offer = await viewer_pc.createOffer()
                await viewer_pc.setLocalDescription(offer)
                assert viewer_pc.localDescription is not None

                await host_pc.setRemoteDescription(
                    RTCSessionDescription(
                        sdp=viewer_pc.localDescription.sdp,
                        type=viewer_pc.localDescription.type,
                    )
                )
                answer = await host_pc.createAnswer()
                await host_pc.setLocalDescription(answer)
                assert host_pc.localDescription is not None

                await viewer_pc.setRemoteDescription(
                    RTCSessionDescription(
                        sdp=host_pc.localDescription.sdp,
                        type=host_pc.localDescription.type,
                    )
                )

                await asyncio.wait_for(dc_open.wait(), timeout=8.0)
                await asyncio.wait_for(screen_info_initial.wait(), timeout=5.0)

                # Verify media track delivers at least 1 decoded video frame to viewer
                remote_video = await asyncio.wait_for(viewer_video_track_fut, timeout=5.0)
                remote_frame = await asyncio.wait_for(remote_video.recv(), timeout=8.0)
                assert remote_frame.width > 0
                assert remote_frame.height > 0

                # Test DataChannel input injection & live quality switching
                viewer_dc.send(json.dumps({"type": "mouse_move", "x": 0.5, "y": 0.5}))
                viewer_dc.send(json.dumps({"type": "key_down", "code": "KeyA"}))
                viewer_dc.send(json.dumps({"type": "set_quality", "preset": "low"}))

                await asyncio.wait_for(screen_info_low.wait(), timeout=5.0)
                assert track.quality == "low"
                assert track.fps == 15
                video_senders = [s for s in host_pc.getSenders() if s.track is track]
                assert len(video_senders) == 1
                vs = video_senders[0]
                assert getattr(vs.transport, "_webdesk_paced", False) is True
                enc = getattr(vs, "_RTCRtpSender__encoder", None)
                assert enc is not None
                assert getattr(enc, "_webdesk_nominal_bitrate", None) == QUALITY_PRESETS["low"]["bitrate"]
                assert getattr(enc, "_webdesk_has_congestion", None) is not None
                assert len(sent_inputs) >= 2
                assert 0x41 in injector.pressed_keys

                # Closing viewer connection/channel triggers release_all on host
                viewer_dc.close()
                for _ in range(30):
                    if 0x41 not in injector.pressed_keys:
                        break
                    await asyncio.sleep(0.05)
                assert injector.pressed_keys == set()
                assert any(
                    msg.get("type") == "screen_info" and msg.get("preset") == "low"
                    for msg in received_messages
                )
            finally:
                await viewer_pc.close()
                await host_pc.close()
                track.stop()

        asyncio.run(_run())

    def test_multi_monitor_switching_updates_frames_and_dynamic_mouse_mapping(
        self,
        monkeypatch,
    ) -> None:
        import host_agent.capture as capture_mod

        fake_monitors = [
            {"left": 0, "top": 0, "width": 3200, "height": 1080},     # virtual desktop (0)
            {"left": 0, "top": 0, "width": 1920, "height": 1080},     # Display 1
            {"left": 1920, "top": 0, "width": 1280, "height": 720},   # Display 2
        ]

        class _FakeMSS:
            def __init__(self) -> None:
                self.monitors = list(fake_monitors)

            def grab(self, rect: dict[str, int]) -> np.ndarray:
                w = int(rect["width"])
                h = int(rect["height"])
                arr = np.zeros((h, w, 4), dtype=np.uint8)
                arr[:, :, 3] = 255
                arr[:, :, 0] = 40 if w == 1920 else (180 if w == 1280 else 90)
                return arr

            def close(self) -> None:
                pass

        class _FakeChannel:
            def __init__(self) -> None:
                self.readyState = "open"
                self.handlers: dict[str, Any] = {}
                self.sent: list[dict[str, Any]] = []

            def on(self, event: str):
                def decorator(fn):
                    self.handlers[event] = fn
                    return fn

                return decorator

            def send(self, text: str) -> None:
                self.sent.append(json.loads(text))

        monkeypatch.setattr(capture_mod, "_create_mss", _FakeMSS)
        # Ensure clean shared grabber state for monitor keys 0, 1, 2
        assert 0 not in _SHARED_GRABBERS and 1 not in _SHARED_GRABBERS and 2 not in _SHARED_GRABBERS

        async def _run() -> None:
            track = ScreenVideoTrack(quality="ultra", monitor_index=1)
            sent_inputs: list[INPUT] = []
            injector = Win32InputInjector(
                monitor_rect=lambda: track.monitor_rect,
                virtual_rect=lambda: track.virtual_rect,
                send_input_fn=lambda arr: sent_inputs.extend(arr) or len(arr),
            )
            ch = _FakeChannel()
            attach_control_channel(
                ch,
                track,
                injector,
                file_transfer_enabled_fn=lambda: False,
            )
            try:
                initial = ch.sent[-1]
                assert initial["type"] == "screen_info"
                assert initial["monitor"] == 1
                assert initial["file_transfer_enabled"] is False
                assert len(initial["monitors"]) == 3
                assert initial["monitors"][-1]["index"] == 0
                assert initial["monitors"][-1]["is_all"] is True

                f1 = await asyncio.wait_for(track.recv(), timeout=5.0)
                assert (f1.width, f1.height) == (1920, 1080)
                ch.handlers["message"](json.dumps({"type": "mouse_move", "x": 0.5, "y": 0.5}))
                dx_mon1 = sent_inputs[-1].mi.dx

                # Switch to Display 2 (1280x720 offset at left=1920)
                ch.handlers["message"](json.dumps({"type": "set_monitor", "monitor": 2}))
                for _ in range(100):
                    if ch.sent[-1].get("monitor") == 2:
                        break
                    await asyncio.sleep(0.01)
                info_m2 = ch.sent[-1]
                assert info_m2["monitor"] == 2
                assert (info_m2["monitor_width"], info_m2["monitor_height"]) == (1280, 720)
                f2 = await asyncio.wait_for(track.recv(), timeout=5.0)
                assert (f2.width, f2.height) == (1280, 720)
                ch.handlers["message"](json.dumps({"type": "mouse_move", "x": 0.5, "y": 0.5}))
                dx_mon2 = sent_inputs[-1].mi.dx
                assert dx_mon2 > dx_mon1
                assert abs(dx_mon1 - round((959.5 / 3199.0) * 65535.0)) <= 1
                assert abs(dx_mon2 - round(((1920.0 + 639.5) / 3199.0) * 65535.0)) <= 1

                # Switch to All Displays (virtual desktop index 0 -> 3200x1080)
                ch.handlers["message"](json.dumps({"type": "set_monitor", "monitor": 0}))
                for _ in range(100):
                    if ch.sent[-1].get("monitor") == 0:
                        break
                    await asyncio.sleep(0.01)
                info_all = ch.sent[-1]
                assert info_all["monitor"] == 0
                assert (info_all["monitor_width"], info_all["monitor_height"]) == (3200, 1080)
                f_all = await asyncio.wait_for(track.recv(), timeout=5.0)
                assert (f_all.width, f_all.height) == (3200, 1080)
                ch.handlers["message"](json.dumps({"type": "mouse_move", "x": 1.0, "y": 1.0}))
                assert sent_inputs[-1].mi.dx == 65535
                assert sent_inputs[-1].mi.dy == 65535

                # get_screen_info refreshes metadata on demand
                before_len = len(ch.sent)
                ch.handlers["message"](json.dumps({"type": "get_screen_info"}))
                assert len(ch.sent) == before_len + 1
                assert ch.sent[-1]["monitor"] == 0
            finally:
                track.stop()
                assert 0 not in _SHARED_GRABBERS
                assert 1 not in _SHARED_GRABBERS
                assert 2 not in _SHARED_GRABBERS

        asyncio.run(_run())

    def test_invalid_monitor_index_reuses_resolved_shared_grabber(self, monkeypatch) -> None:
        import host_agent.capture as capture_mod

        fake_monitors = [
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
        ]

        class _FakeMSS:
            def __init__(self) -> None:
                self.monitors = list(fake_monitors)

            def grab(self, rect: dict[str, int]) -> np.ndarray:
                return np.zeros((int(rect["height"]), int(rect["width"]), 4), dtype=np.uint8)

            def close(self) -> None:
                pass

        monkeypatch.setattr(capture_mod, "_create_mss", _FakeMSS)
        t1 = ScreenVideoTrack(quality="balanced", monitor_index=1)
        t_fallback = ScreenVideoTrack(quality="low", monitor_index=99)
        try:
            assert t1._grabber is not None
            assert t_fallback._grabber is t1._grabber
            assert _SHARED_GRABBERS.get(1) is t1._grabber
            assert 99 not in _SHARED_GRABBERS
            assert t1._grabber.refcount == 2
        finally:
            t_fallback.stop()
            assert t1._grabber is not None
            assert t1._grabber.refcount == 1
            t1.stop()
            assert 1 not in _SHARED_GRABBERS

    def test_files_datachannel_webrtc_loopback_upload_and_download(self, tmp_path: Path) -> None:
        async def _run() -> None:
            transfers_dir = tmp_path / "transfers"
            transfers_dir.mkdir()
            host_pc = RTCPeerConnection()
            viewer_pc = RTCPeerConnection()

            upload_payload = bytes((i * 53 + 17) % 256 for i in range(FILE_CHUNK_SIZE * 3 + 512))
            expected_sha = hashlib.sha256(upload_payload).hexdigest()

            fs_status_ready = asyncio.Event()
            upload_ready = asyncio.Event()
            upload_done = asyncio.Event()
            download_done = asyncio.Event()
            uploaded_path_holder: list[str] = []
            dl_chunks: list[bytes] = []
            tid_up = "abcdef0123456789"
            tid_dl = "9876543210fedcba"

            @host_pc.on("datachannel")
            def on_host_dc(channel: Any) -> None:
                if channel.label == "files":
                    attach_file_channel(
                        channel,
                        is_enabled_fn=lambda: True,
                        default_dir=transfers_dir,
                        allowed_roots=[transfers_dir],
                    )

            try:
                viewer_files = viewer_pc.createDataChannel("files")

                @viewer_files.on("message")
                def on_viewer_msg(msg: str | bytes) -> None:
                    if isinstance(msg, bytes):
                        if msg[:16].decode("ascii") == tid_dl:
                            dl_chunks.append(msg[16:])
                        return
                    data = json.loads(msg)
                    t = data.get("type")
                    if t == "fs_status":
                        fs_status_ready.set()
                    elif t == "upload_ready" and data.get("transfer_id") == tid_up:
                        upload_ready.set()
                    elif t == "upload_complete" and data.get("transfer_id") == tid_up:
                        uploaded_path_holder.append(data["path"])
                        upload_done.set()
                    elif t == "download_end" and data.get("transfer_id") == tid_dl:
                        download_done.set()

                offer = await viewer_pc.createOffer()
                await viewer_pc.setLocalDescription(offer)
                assert viewer_pc.localDescription is not None
                await host_pc.setRemoteDescription(
                    RTCSessionDescription(
                        sdp=viewer_pc.localDescription.sdp,
                        type=viewer_pc.localDescription.type,
                    )
                )
                answer = await host_pc.createAnswer()
                await host_pc.setLocalDescription(answer)
                assert host_pc.localDescription is not None
                await viewer_pc.setRemoteDescription(
                    RTCSessionDescription(
                        sdp=host_pc.localDescription.sdp,
                        type=host_pc.localDescription.type,
                    )
                )

                await asyncio.wait_for(fs_status_ready.wait(), timeout=8.0)

                viewer_files.send(
                    json.dumps(
                        {
                            "type": "upload_start",
                            "transfer_id": tid_up,
                            "name": "loopback_test.bin",
                            "size": len(upload_payload),
                        }
                    )
                )
                await asyncio.wait_for(upload_ready.wait(), timeout=5.0)

                tid_up_b = tid_up.encode("ascii")
                for offset in range(0, len(upload_payload), FILE_CHUNK_SIZE):
                    viewer_files.send(tid_up_b + upload_payload[offset : offset + FILE_CHUNK_SIZE])
                viewer_files.send(json.dumps({"type": "upload_end", "transfer_id": tid_up}))

                await asyncio.wait_for(upload_done.wait(), timeout=10.0)
                saved_path = Path(uploaded_path_holder[0])
                assert saved_path.is_file()
                assert hashlib.sha256(saved_path.read_bytes()).hexdigest() == expected_sha

                viewer_files.send(
                    json.dumps(
                        {
                            "type": "download_request",
                            "transfer_id": tid_dl,
                            "path": str(saved_path),
                        }
                    )
                )
                await asyncio.wait_for(download_done.wait(), timeout=10.0)
                assert all(len(chunk) + 16 <= 65536 for chunk in dl_chunks)
                assert hashlib.sha256(b"".join(dl_chunks)).hexdigest() == expected_sha
            finally:
                await viewer_pc.close()
                await host_pc.close()

        asyncio.run(_run())


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self) -> None:
        pass


class TestRTCHostAgentSignaling:
    def test_incoming_request_password_and_consent_paths(self, tmp_path) -> None:
        async def _run() -> None:
            cfg = HostConfig.load(tmp_path / "host_config.json")
            cfg.set_password("opensesame")

            fake_ws = _FakeWebSocket()
            session_events: list[tuple[bool, dict[str, Any] | None]] = []

            async def deny_consent(session_id: str, viewer_name: str, viewer_ip: str) -> bool:
                return False

            agent = RTCHostAgent(
                cfg,
                auto_accept=False,
                consent_timeout=0.5,
                on_session_change=lambda active, info: session_events.append((active, info)),
                on_consent_request=deny_consent,
                track_factory=lambda q: ScreenVideoTrack(quality=q),
                injector_factory=lambda tr: Win32InputInjector(
                    monitor_rect=tr.monitor_rect,
                    virtual_rect=tr.virtual_rect,
                    send_input_fn=lambda arr: len(arr),
                ),
            )
            agent._ws = fake_ws

            try:
                # 1. Wrong password -> immediate invalid_password rejection
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "incoming_request",
                            "session_id": "s-wrong",
                            "viewer_name": "BadViewer",
                            "viewer_ip": "10.0.0.2",
                            "password": "wrong",
                        }
                    )
                )
                assert fake_ws.sent[-1] == {
                    "type": "connect_response",
                    "session_id": "s-wrong",
                    "accepted": False,
                    "reason": "invalid_password",
                }

                # 2. Correct password -> immediate acceptance + WebRTC PC prepared
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "incoming_request",
                            "session_id": "s-ok",
                            "viewer_name": "GoodViewer",
                            "viewer_ip": "10.0.0.3",
                            "password": "opensesame",
                        }
                    )
                )
                assert fake_ws.sent[-1]["type"] == "connect_response"
                assert fake_ws.sent[-1]["session_id"] == "s-ok"
                assert fake_ws.sent[-1]["accepted"] is True
                assert fake_ws.sent[-1]["reason"] == ""
                assert isinstance(fake_ws.sent[-1].get("auth_token"), str)
                assert len(fake_ws.sent[-1]["auth_token"]) == 64
                assert session_events[-1][0] is True

                # Exchange real offer -> sdp_answer sent back via signaling ws
                viewer_pc = RTCPeerConnection()
                viewer_pc.addTransceiver("video", direction="recvonly")
                viewer_pc.createDataChannel("control")
                offer = await viewer_pc.createOffer()
                await viewer_pc.setLocalDescription(offer)

                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "sdp_offer",
                            "session_id": "s-ok",
                            "sdp": viewer_pc.localDescription.sdp,
                            "sdp_type": viewer_pc.localDescription.type,
                        }
                    )
                )
                answer_msg = fake_ws.sent[-1]
                assert answer_msg["type"] == "sdp_answer"
                assert answer_msg["session_id"] == "s-ok"
                assert answer_msg["sdp_type"] == "answer"
                assert "m=video" in answer_msg["sdp"]
                assert "b=AS:16000" in answer_msg["sdp"]
                await viewer_pc.close()

                # End session cleanly
                await agent._handle_message(
                    json.dumps({"type": "session_ended", "session_id": "s-ok", "reason": "done"})
                )
                assert session_events[-1] == (False, None)

                # 3. Interactive consent rejection when password omitted
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "incoming_request",
                            "session_id": "s-consent",
                            "viewer_name": "PromptViewer",
                            "viewer_ip": "10.0.0.4",
                            "password": None,
                        }
                    )
                )
                await asyncio.sleep(0.05)
                assert fake_ws.sent[-1] == {
                    "type": "connect_response",
                    "session_id": "s-consent",
                    "accepted": False,
                    "reason": "declined_by_user",
                }
            finally:
                await agent.stop()

        asyncio.run(_run())

    def test_auth_token_auto_login_and_revocation_on_password_change(self, tmp_path) -> None:
        async def _run() -> None:
            cfg = HostConfig.load(tmp_path / "host_config.json")
            cfg.set_password("firstpass")
            fake_ws = _FakeWebSocket()
            consent_calls = 0

            async def _consent(_sid: str, _name: str, _ip: str) -> bool:
                nonlocal consent_calls
                consent_calls += 1
                return False

            agent = RTCHostAgent(
                cfg,
                auto_accept=False,
                consent_timeout=0.5,
                on_consent_request=_consent,
                track_factory=lambda q: ScreenVideoTrack(quality=q),
                injector_factory=lambda tr: Win32InputInjector(
                    monitor_rect=tr.monitor_rect,
                    virtual_rect=tr.virtual_rect,
                    send_input_fn=lambda arr: len(arr),
                ),
            )
            agent._ws = fake_ws

            try:
                # 1. Password login returns an issued cryptographic auth_token.
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "incoming_request",
                            "session_id": "s-pw",
                            "viewer_name": "DeskViewer",
                            "viewer_ip": "10.0.0.50",
                            "password": "firstpass",
                        }
                    )
                )
                pw_resp = fake_ws.sent[-1]
                assert pw_resp["accepted"] is True
                issued_token = pw_resp["auth_token"]
                assert isinstance(issued_token, str) and len(issued_token) == 64
                assert cfg.verify_auth_token(issued_token) is True
                assert consent_calls == 0

                await agent._handle_message(
                    json.dumps({"type": "session_ended", "session_id": "s-pw", "reason": "done"})
                )

                # 2. Second connection sends ONLY auth_token (no password) -> auto-accepted immediately.
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "incoming_request",
                            "session_id": "s-tok",
                            "viewer_name": "DeskViewer",
                            "viewer_ip": "10.0.0.50",
                            "password": None,
                            "auth_token": issued_token,
                        }
                    )
                )
                tok_resp = fake_ws.sent[-1]
                assert tok_resp["session_id"] == "s-tok"
                assert tok_resp["accepted"] is True
                assert tok_resp["auth_token"] == issued_token
                assert consent_calls == 0

                await agent._handle_message(
                    json.dumps({"type": "session_ended", "session_id": "s-tok", "reason": "done"})
                )

                # 3. Rotating password immediately invalidates the previously issued auth_token.
                cfg.set_password("newpass")
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "incoming_request",
                            "session_id": "s-stale",
                            "viewer_name": "DeskViewer",
                            "viewer_ip": "10.0.0.50",
                            "password": None,
                            "auth_token": issued_token,
                        }
                    )
                )
                assert fake_ws.sent[-1] == {
                    "type": "connect_response",
                    "session_id": "s-stale",
                    "accepted": False,
                    "reason": "invalid_auth_token",
                }
                assert consent_calls == 0
            finally:
                await agent.stop()

        asyncio.run(_run())

    def test_multi_viewer_concurrent_loopback_and_isolated_disconnect(self, tmp_path) -> None:
        async def _run() -> None:
            cfg = HostConfig.load(tmp_path / "host_config.json")
            fake_ws = _FakeWebSocket()
            session_events: list[tuple[bool, dict[str, Any] | None]] = []
            tracks: list[ScreenVideoTrack] = []
            injectors: list[Win32InputInjector] = []

            def _make_track(q: str) -> ScreenVideoTrack:
                tr = ScreenVideoTrack(quality=q, monitor_index=1)
                tracks.append(tr)
                return tr

            def _make_injector(tr: ScreenVideoTrack) -> Win32InputInjector:
                inj = Win32InputInjector(
                    monitor_rect=tr.monitor_rect,
                    virtual_rect=tr.virtual_rect,
                    send_input_fn=lambda arr: len(arr),
                )
                injectors.append(inj)
                return inj

            agent = RTCHostAgent(
                cfg,
                quality="high",
                auto_accept=True,
                max_sessions=2,
                on_session_change=lambda active, info: session_events.append((active, info)),
                track_factory=_make_track,
                injector_factory=_make_injector,
            )
            agent._ws = fake_ws

            viewer_pc = RTCPeerConnection()
            viewer_phone = RTCPeerConnection()

            async def _setup_viewer(
                session_id: str,
                viewer_name: str,
                viewer_ip: str,
                pc: RTCPeerConnection,
            ) -> tuple[Any, Any, asyncio.Event, asyncio.Event, asyncio.Future[Any]]:
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "incoming_request",
                            "session_id": session_id,
                            "viewer_name": viewer_name,
                            "viewer_ip": viewer_ip,
                        }
                    )
                )
                resp = [
                    m
                    for m in fake_ws.sent
                    if m.get("type") == "connect_response" and m.get("session_id") == session_id
                ][-1]
                assert resp["accepted"] is True

                video_fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
                dc_open = asyncio.Event()
                info_initial = asyncio.Event()
                info_low = asyncio.Event()

                @pc.on("track")
                def _on_track(remote_track: Any) -> None:
                    if remote_track.kind == "video" and not video_fut.done():
                        video_fut.set_result(remote_track)

                pc.addTransceiver("video", direction="recvonly")
                dc = pc.createDataChannel("control")

                @dc.on("open")
                def _on_open() -> None:
                    dc_open.set()

                @dc.on("message")
                def _on_msg(msg: str | bytes) -> None:
                    data = json.loads(msg.decode("utf-8") if isinstance(msg, bytes) else msg)
                    if data.get("type") == "screen_info":
                        if data.get("preset") == "high":
                            info_initial.set()
                        elif data.get("preset") == "low":
                            info_low.set()

                offer = await pc.createOffer()
                await pc.setLocalDescription(offer)
                assert pc.localDescription is not None

                sent_before = len(fake_ws.sent)
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "sdp_offer",
                            "session_id": session_id,
                            "sdp": pc.localDescription.sdp,
                            "sdp_type": pc.localDescription.type,
                        }
                    )
                )
                answer_msg = [
                    m
                    for m in fake_ws.sent[sent_before:]
                    if m.get("type") == "sdp_answer" and m.get("session_id") == session_id
                ][-1]
                await pc.setRemoteDescription(
                    RTCSessionDescription(sdp=answer_msg["sdp"], type=answer_msg["sdp_type"])
                )
                return dc, info_initial, info_low, dc_open, video_fut

            try:
                dc_pc, pc_info_hi, _pc_info_lo, pc_dc_open, pc_video_fut = await _setup_viewer(
                    "s-pc", "DesktopPC", "10.0.0.10", viewer_pc
                )
                dc_phone, phone_info_hi, phone_info_lo, phone_dc_open, phone_video_fut = (
                    await _setup_viewer("s-phone", "PhoneViewer", "10.0.0.11", viewer_phone)
                )

                assert agent.active_session_count == 2
                assert session_events[-1][0] is True
                last_info = session_events[-1][1]
                assert last_info is not None
                assert last_info["count"] == 2
                assert [s["session_id"] for s in last_info["sessions"]] == ["s-pc", "s-phone"]
                assert tracks[0]._grabber is tracks[1]._grabber

                # Third viewer rejected immediately as host_busy while max_sessions=2 is full.
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "incoming_request",
                            "session_id": "s-tablet",
                            "viewer_name": "Tablet",
                            "viewer_ip": "10.0.0.12",
                        }
                    )
                )
                assert fake_ws.sent[-1] == {
                    "type": "connect_response",
                    "session_id": "s-tablet",
                    "accepted": False,
                    "reason": "host_busy",
                }
                assert agent.active_session_count == 2

                await asyncio.wait_for(
                    asyncio.gather(
                        pc_dc_open.wait(),
                        phone_dc_open.wait(),
                        pc_info_hi.wait(),
                        phone_info_hi.wait(),
                    ),
                    timeout=8.0,
                )

                remote_video_pc, remote_video_phone = await asyncio.wait_for(
                    asyncio.gather(pc_video_fut, phone_video_fut),
                    timeout=8.0,
                )
                frame_pc_1, frame_phone_1 = await asyncio.wait_for(
                    asyncio.gather(remote_video_pc.recv(), remote_video_phone.recv()),
                    timeout=10.0,
                )
                assert frame_pc_1.width > 0 and frame_phone_1.width > 0

                # Viewer 2 switches to low quality without affecting Viewer 1.
                dc_phone.send(json.dumps({"type": "set_quality", "preset": "low"}))
                await asyncio.wait_for(phone_info_lo.wait(), timeout=5.0)
                assert tracks[1].quality == "low"
                assert tracks[1].fps == 15
                assert tracks[0].quality == "high"
                assert tracks[0].fps == 30

                # Hold distinct keys per session and disconnect only Viewer 2.
                dc_pc.send(json.dumps({"type": "key_down", "code": "KeyA"}))
                dc_phone.send(json.dumps({"type": "key_down", "code": "KeyB"}))
                for _ in range(40):
                    if 0x41 in injectors[0].pressed_keys and 0x42 in injectors[1].pressed_keys:
                        break
                    await asyncio.sleep(0.05)
                assert 0x41 in injectors[0].pressed_keys
                assert 0x42 in injectors[1].pressed_keys

                await agent.disconnect_session(reason="ended_by_host", session_id="s-phone")
                assert any(
                    m.get("type") == "end_session" and m.get("session_id") == "s-phone"
                    for m in fake_ws.sent
                )
                assert injectors[1].pressed_keys == set()
                assert 0x41 in injectors[0].pressed_keys
                assert agent.active_session_count == 1
                assert session_events[-1][0] is True
                assert session_events[-1][1] is not None
                assert session_events[-1][1]["count"] == 1

                # Viewer 1 keeps receiving decoded video frames cleanly.
                frame_pc_2 = await asyncio.wait_for(remote_video_pc.recv(), timeout=8.0)
                assert frame_pc_2.width > 0 and frame_pc_2.height > 0
            finally:
                await viewer_phone.close()
                await viewer_pc.close()
                await agent.stop()

            assert injectors[0].pressed_keys == set()
            assert agent.active_session_count == 0
            assert session_events[-1] == (False, None)
            assert 1 not in _SHARED_GRABBERS

        asyncio.run(_run())

    def test_pending_consent_reject_does_not_emit_spurious_inactive(self, tmp_path) -> None:
        async def _run() -> None:
            cfg = HostConfig.load(tmp_path / "host_config.json")
            fake_ws = _FakeWebSocket()
            session_events: list[tuple[bool, dict[str, Any] | None]] = []
            gates: dict[str, asyncio.Future[bool]] = {}
            cancelled: list[str] = []

            async def _consent(session_id: str, _name: str, _ip: str) -> bool:
                fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                gates[session_id] = fut
                return await fut

            agent = RTCHostAgent(
                cfg,
                auto_accept=False,
                max_sessions=2,
                consent_timeout=5.0,
                on_session_change=lambda active, info: session_events.append((active, info)),
                on_consent_request=_consent,
                on_consent_cancelled=lambda sid: cancelled.append(sid),
                track_factory=lambda q: ScreenVideoTrack(quality=q),
                injector_factory=lambda tr: Win32InputInjector(
                    monitor_rect=tr.monitor_rect,
                    virtual_rect=tr.virtual_rect,
                    send_input_fn=lambda arr: len(arr),
                ),
            )
            agent._ws = fake_ws

            try:
                for sid in ("p1", "p2"):
                    await agent._handle_message(
                        json.dumps(
                            {
                                "type": "incoming_request",
                                "session_id": sid,
                                "viewer_name": sid,
                                "viewer_ip": "10.0.0.20",
                            }
                        )
                    )
                await asyncio.sleep(0)
                assert set(gates.keys()) == {"p1", "p2"}

                # Third request exceeds active + pending limit (0 + 2 >= 2).
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "incoming_request",
                            "session_id": "p3",
                            "viewer_name": "p3",
                            "viewer_ip": "10.0.0.21",
                        }
                    )
                )
                assert fake_ws.sent[-1]["reason"] == "host_busy"

                # Reject p1 -> must not emit (False, None) because no session was active.
                gates["p1"].set_result(False)
                await asyncio.sleep(0.05)
                assert session_events == []
                assert any(
                    m.get("type") == "connect_response"
                    and m.get("session_id") == "p1"
                    and m.get("reason") == "declined_by_user"
                    for m in fake_ws.sent
                )

                # Remote end cancels p2 cleanly once without spurious inactive event.
                await agent._handle_message(
                    json.dumps({"type": "session_ended", "session_id": "p2", "reason": "cancelled"})
                )
                assert cancelled == ["p2"]
                assert session_events == []
            finally:
                await agent.stop()

        asyncio.run(_run())

    def test_invalid_sdp_offer_isolates_error_and_env_max_sessions(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        monkeypatch.setenv("WEBDESK_MAX_SESSIONS_PER_HOST", "3")
        assert default_max_sessions() == 3
        monkeypatch.setenv("WEBDESK_MAX_SESSIONS_PER_HOST", "not-a-number")
        assert default_max_sessions() == DEFAULT_MAX_SESSIONS
        monkeypatch.delenv("WEBDESK_MAX_SESSIONS_PER_HOST", raising=False)

        async def _run() -> None:
            cfg = HostConfig.load(tmp_path / "host_config.json")
            fake_ws = _FakeWebSocket()
            agent = RTCHostAgent(
                cfg,
                auto_accept=True,
                max_sessions=2,
                track_factory=lambda q: ScreenVideoTrack(quality=q),
                injector_factory=lambda tr: Win32InputInjector(
                    monitor_rect=tr.monitor_rect,
                    virtual_rect=tr.virtual_rect,
                    send_input_fn=lambda arr: len(arr),
                ),
            )
            agent._ws = fake_ws

            viewer_good = RTCPeerConnection()
            try:
                for sid, name in (("s-good", "GoodPC"), ("s-bad", "BadPC")):
                    await agent._handle_message(
                        json.dumps(
                            {
                                "type": "incoming_request",
                                "session_id": sid,
                                "viewer_name": name,
                                "viewer_ip": "10.0.0.30",
                            }
                        )
                    )
                assert agent.active_session_count == 2

                # Malformed SDP offer for s-bad must only disconnect s-bad with sdp_error.
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "sdp_offer",
                            "session_id": "s-bad",
                            "sdp": "v=0\r\nnot-a-valid-sdp",
                            "sdp_type": "offer",
                        }
                    )
                )
                assert agent.active_session_count == 1
                assert agent._active_session_id == "s-good"
                assert any(
                    m.get("type") == "end_session"
                    and m.get("session_id") == "s-bad"
                    and m.get("reason") == "sdp_error"
                    for m in fake_ws.sent
                )

                # s-good remains healthy and completes SDP offer/answer cleanly.
                viewer_good.addTransceiver("video", direction="recvonly")
                viewer_good.createDataChannel("control")
                offer = await viewer_good.createOffer()
                await viewer_good.setLocalDescription(offer)
                assert viewer_good.localDescription is not None

                sent_before = len(fake_ws.sent)
                await agent._handle_message(
                    json.dumps(
                        {
                            "type": "sdp_offer",
                            "session_id": "s-good",
                            "sdp": viewer_good.localDescription.sdp,
                            "sdp_type": viewer_good.localDescription.type,
                        }
                    )
                )
                assert any(
                    m.get("type") == "sdp_answer" and m.get("session_id") == "s-good"
                    for m in fake_ws.sent[sent_before:]
                )
            finally:
                await viewer_good.close()
                await agent.stop()

        asyncio.run(_run())

    def test_signaling_url_helpers_and_ice_cache_refresh(self, tmp_path, monkeypatch) -> None:
        import host_agent.rtc_host as rtc_mod
        from aiortc import RTCIceServer

        assert normalize_signaling_url("https://desk.tenmien.com") == "wss://desk.tenmien.com/ws"
        assert normalize_signaling_url("desk.tenmien.com") == "wss://desk.tenmien.com/ws"
        assert normalize_signaling_url("https://desk.tenmien.com/sub") == "wss://desk.tenmien.com/sub/ws"
        assert normalize_signaling_url("localhost") == "ws://localhost:17890/ws"
        assert normalize_signaling_url("localhost:9000") == "ws://localhost:9000/ws"
        assert normalize_signaling_url("127.0.0.1") == "ws://127.0.0.1:17890/ws"
        assert normalize_signaling_url("[::1]") == "ws://[::1]:17890/ws"
        assert normalize_signaling_url("http://192.168.1.5:17890") == "ws://192.168.1.5:17890/ws"
        assert is_local_signaling_url("ws://localhost:17890/ws") is True
        assert is_local_signaling_url("wss://desk.tenmien.com/ws") is False
        assert derive_viewer_url("wss://desk.tenmien.com/ws") == "https://desk.tenmien.com"
        assert derive_viewer_url("ws://192.168.1.222:17890/ws") == "http://192.168.1.222:17890"

        calls: list[str] = []
        fake_now = [1000.0]

        def _fake_fetch(url: str) -> list[RTCIceServer]:
            calls.append(url)
            return [RTCIceServer(urls=f"stun:s{len(calls)}.example.com:3478")]

        monkeypatch.setattr(rtc_mod, "fetch_ice_servers", _fake_fetch)
        monkeypatch.setattr(rtc_mod.time, "monotonic", lambda: fake_now[0])

        async def _run() -> None:
            cfg = HostConfig.load(tmp_path / "host_config.json")
            agent = RTCHostAgent(cfg)
            await agent._ensure_fresh_ice_servers(force=False)
            assert len(calls) == 1

            fake_now[0] += ICE_CACHE_TTL - 10.0
            await agent._ensure_fresh_ice_servers(force=False)
            assert len(calls) == 1

            fake_now[0] += 15.0
            await agent._ensure_fresh_ice_servers(force=False)
            assert len(calls) == 2

            pinned = RTCHostAgent(cfg, ice_servers=[RTCIceServer(urls="stun:pinned:3478")])
            await pinned._ensure_fresh_ice_servers(force=True)
            assert len(calls) == 2

        asyncio.run(_run())
