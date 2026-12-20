"""Screen capture WebRTC VideoStreamTrack for WebDesk Host Agent."""

from __future__ import annotations

import asyncio
import fractions
import logging
import multiprocessing
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import av
import mss
import numpy as np
from aiortc import VideoStreamTrack
from aiortc.mediastreams import MediaStreamError

logger = logging.getLogger(__name__)

VIDEO_CLOCK_RATE = 90000
VIDEO_TIME_BASE = fractions.Fraction(1, VIDEO_CLOCK_RATE)

QUALITY_PRESETS: dict[str, dict[str, int]] = {
    "low": {"max_width": 1280, "fps": 15, "bitrate": 3_000_000},
    "balanced": {"max_width": 1920, "fps": 24, "bitrate": 8_000_000},
    "high": {"max_width": 2560, "fps": 30, "bitrate": 12_000_000},
    "ultra": {"max_width": 3840, "fps": 24, "bitrate": 16_000_000},
}

QUALITY_ENCODER_TUNING: dict[str, dict[str, int]] = {
    "low": {"crf": 23, "min_bitrate": 1_000_000, "max_bitrate": 4_000_000, "vpx_qmax": 40},
    "balanced": {"crf": 19, "min_bitrate": 2_500_000, "max_bitrate": 10_000_000, "vpx_qmax": 34},
    "high": {"crf": 17, "min_bitrate": 4_000_000, "max_bitrate": 16_000_000, "vpx_qmax": 28},
    "ultra": {"crf": 16, "min_bitrate": 6_000_000, "max_bitrate": 24_000_000, "vpx_qmax": 24},
}

_CODEC_PATCH_LOCK = threading.Lock()

SHARED_GRAB_CACHE_TTL = 0.014
_GRABBERS_LOCK = threading.Lock()
_SHARED_GRABBERS: dict[int, _SharedMonitorGrabber] = {}


def configure_high_bitrate_codecs() -> None:
    """Configure aiortc RTP history, packet MTU, and H.264/VP8 encoders for crisp text."""
    with _CODEC_PATCH_LOCK:
        try:
            import aiortc.rtcrtpsender as rtcrtpsender
            import aiortc.rtp as rtp

            rtp.RTP_HISTORY_SIZE = 2048
            rtcrtpsender.RTP_HISTORY_SIZE = 2048
        except Exception as exc:
            logger.debug("Failed to raise aiortc RTP_HISTORY_SIZE: %s", exc)

        try:
            import aiortc.codecs.h264 as h264

            h264.MIN_BITRATE = 1_000_000
            h264.DEFAULT_BITRATE = 10_000_000
            h264.MAX_BITRATE = 28_000_000
            h264.PACKET_MAX = 1200

            if not getattr(h264.H264Encoder, "_webdesk_patched", False):
                orig_h264_init = h264.H264Encoder.__init__

                def _h264_init(self: Any) -> None:
                    orig_h264_init(self)
                    self._webdesk_lock = threading.RLock()
                    self._webdesk_crf = 17
                    self._webdesk_fps = h264.MAX_FRAME_RATE
                    self._webdesk_min_bitrate = h264.MIN_BITRATE
                    self._webdesk_max_bitrate = h264.MAX_BITRATE
                    self._webdesk_nominal_bitrate = h264.DEFAULT_BITRATE
                    self._webdesk_has_congestion: Callable[[], bool] | None = None
                    self._active_bitrate = h264.DEFAULT_BITRATE
                    self._active_crf = 17
                    self._active_fps = h264.MAX_FRAME_RATE
                    self._H264Encoder__target_bitrate = h264.DEFAULT_BITRATE

                def _h264_get_target_bitrate(self: Any) -> int:
                    with self._webdesk_lock:
                        return int(self._H264Encoder__target_bitrate)

                def _h264_set_target_bitrate(self: Any, bitrate: int) -> None:
                    with self._webdesk_lock:
                        floor_br = max(
                            h264.MIN_BITRATE,
                            int(getattr(self, "_webdesk_min_bitrate", h264.MIN_BITRATE)),
                        )
                        ceil_br = min(
                            h264.MAX_BITRATE,
                            int(getattr(self, "_webdesk_max_bitrate", h264.MAX_BITRATE)),
                        )
                        if ceil_br < floor_br:
                            ceil_br = floor_br
                        nominal_br = int(
                            getattr(self, "_webdesk_nominal_bitrate", h264.DEFAULT_BITRATE)
                        )
                        incoming = int(bitrate)
                        if incoming < nominal_br:
                            cb = getattr(self, "_webdesk_has_congestion", None)
                            congested = False
                            if cb is not None:
                                try:
                                    congested = bool(cb())
                                except Exception:
                                    congested = False
                            if not congested:
                                floor_br = max(floor_br, int(nominal_br * 0.8))
                                if ceil_br < floor_br:
                                    ceil_br = floor_br
                        self._H264Encoder__target_bitrate = max(floor_br, min(incoming, ceil_br))

                def _h264_apply_webdesk_profile(self: Any, settings: dict[str, int]) -> None:
                    with self._webdesk_lock:
                        if "crf" in settings:
                            self._webdesk_crf = int(settings["crf"])
                        if "fps" in settings:
                            self._webdesk_fps = max(1, int(settings["fps"]))
                        if "min_bitrate" in settings:
                            self._webdesk_min_bitrate = int(settings["min_bitrate"])
                        if "max_bitrate" in settings:
                            self._webdesk_max_bitrate = int(settings["max_bitrate"])
                        if "bitrate" in settings:
                            nominal = int(settings["bitrate"])
                            self._webdesk_nominal_bitrate = nominal
                            floor_br = max(
                                h264.MIN_BITRATE,
                                int(getattr(self, "_webdesk_min_bitrate", h264.MIN_BITRATE)),
                            )
                            ceil_br = min(
                                h264.MAX_BITRATE,
                                int(getattr(self, "_webdesk_max_bitrate", h264.MAX_BITRATE)),
                            )
                            if ceil_br < floor_br:
                                ceil_br = floor_br
                            self._H264Encoder__target_bitrate = max(
                                floor_br, min(nominal, ceil_br)
                            )

                def _h264_encode_frame(self: Any, frame: av.VideoFrame, force_keyframe: bool):
                    with self._webdesk_lock:
                        desired_crf = int(getattr(self, "_webdesk_crf", 17))
                        desired_fps = max(1, int(getattr(self, "_webdesk_fps", h264.MAX_FRAME_RATE)))
                        desired_br = int(self._H264Encoder__target_bitrate)
                        active_br = max(1, int(getattr(self, "_active_bitrate", desired_br)))

                        if self.codec is not None and (
                            frame.width != self.codec.width
                            or frame.height != self.codec.height
                            or desired_crf != getattr(self, "_active_crf", desired_crf)
                            or desired_fps != getattr(self, "_active_fps", desired_fps)
                            or abs(desired_br - active_br) / active_br > 0.35
                        ):
                            self.reset()

                        frame.pict_type = (
                            av.video.frame.PictureType.I
                            if force_keyframe
                            else av.video.frame.PictureType.NONE
                        )

                        if self.codec is None:
                            codec = av.CodecContext.create("libx264", "w")
                            codec.width = frame.width
                            codec.height = frame.height
                            codec.pix_fmt = "yuv420p"
                            codec.framerate = fractions.Fraction(desired_fps, 1)
                            codec.time_base = fractions.Fraction(1, desired_fps)
                            codec.colorspace = 1
                            codec.color_primaries = 1
                            codec.color_trc = 1
                            max_kbps = max(1000, desired_br // 1000)
                            codec.options = {
                                "preset": "superfast",
                                "tune": "zerolatency",
                                "crf": str(desired_crf),
                                "maxrate": f"{max_kbps}k",
                                "bufsize": f"{max_kbps}k",
                                "x264-params": "keyint=300:min-keyint=30:scenecut=0:repeat-headers=1",
                            }
                            codec.profile = "Baseline"
                            self.codec = codec
                            self._active_bitrate = desired_br
                            self._active_crf = desired_crf
                            self._active_fps = desired_fps

                        data_to_send = b""
                        for package in self.codec.encode(frame):
                            data_to_send += bytes(package)

                    if data_to_send:
                        yield from self._split_bitstream(data_to_send)

                h264.H264Encoder.__init__ = _h264_init
                h264.H264Encoder.target_bitrate = property(
                    _h264_get_target_bitrate,
                    _h264_set_target_bitrate,
                    doc="Target bitrate in bits per second (loss-aware WebDesk REMB clamping).",
                )
                h264.H264Encoder.apply_webdesk_profile = _h264_apply_webdesk_profile
                h264.H264Encoder._encode_frame = _h264_encode_frame
                h264.H264Encoder._webdesk_patched = True
        except Exception as exc:
            logger.debug("Failed to configure aiortc H.264 encoder: %s", exc)

        try:
            import aiortc.codecs.vpx as vpx

            vpx.MIN_BITRATE = 1_500_000
            vpx.DEFAULT_BITRATE = 8_000_000
            vpx.MAX_BITRATE = 20_000_000
            vpx.PACKET_MAX = 1200

            if not getattr(vpx.Vp8Encoder, "_webdesk_patched", False):
                orig_vpx_init = vpx.Vp8Encoder.__init__

                def _vpx_init(self: Any) -> None:
                    orig_vpx_init(self)
                    self._webdesk_lock = threading.RLock()
                    self._webdesk_vpx_qmax = 28
                    self._webdesk_fps = vpx.MAX_FRAME_RATE
                    self._webdesk_min_bitrate = vpx.MIN_BITRATE
                    self._webdesk_max_bitrate = vpx.MAX_BITRATE
                    self._webdesk_nominal_bitrate = vpx.DEFAULT_BITRATE
                    self._webdesk_has_congestion: Callable[[], bool] | None = None
                    self._active_bitrate = vpx.DEFAULT_BITRATE
                    self._active_vpx_qmax = 28
                    self._Vp8Encoder__target_bitrate = vpx.DEFAULT_BITRATE

                def _vpx_get_target_bitrate(self: Any) -> int:
                    with self._webdesk_lock:
                        return int(self._Vp8Encoder__target_bitrate)

                def _vpx_set_target_bitrate(self: Any, bitrate: int) -> None:
                    with self._webdesk_lock:
                        floor_br = max(
                            vpx.MIN_BITRATE,
                            int(getattr(self, "_webdesk_min_bitrate", vpx.MIN_BITRATE)),
                        )
                        ceil_br = min(
                            vpx.MAX_BITRATE,
                            int(getattr(self, "_webdesk_max_bitrate", vpx.MAX_BITRATE)),
                        )
                        if ceil_br < floor_br:
                            ceil_br = floor_br
                        nominal_br = int(
                            getattr(self, "_webdesk_nominal_bitrate", vpx.DEFAULT_BITRATE)
                        )
                        incoming = int(bitrate)
                        if incoming < nominal_br:
                            cb = getattr(self, "_webdesk_has_congestion", None)
                            congested = False
                            if cb is not None:
                                try:
                                    congested = bool(cb())
                                except Exception:
                                    congested = False
                            if not congested:
                                floor_br = max(floor_br, int(nominal_br * 0.8))
                                if ceil_br < floor_br:
                                    ceil_br = floor_br
                        self._Vp8Encoder__target_bitrate = max(floor_br, min(incoming, ceil_br))

                def _vpx_apply_webdesk_profile(self: Any, settings: dict[str, int]) -> None:
                    with self._webdesk_lock:
                        if "vpx_qmax" in settings:
                            self._webdesk_vpx_qmax = int(settings["vpx_qmax"])
                        if "fps" in settings:
                            self._webdesk_fps = max(1, int(settings["fps"]))
                        if "min_bitrate" in settings:
                            self._webdesk_min_bitrate = int(settings["min_bitrate"])
                        if "max_bitrate" in settings:
                            self._webdesk_max_bitrate = int(settings["max_bitrate"])
                        if "bitrate" in settings:
                            nominal = int(settings["bitrate"])
                            self._webdesk_nominal_bitrate = nominal
                            floor_br = max(
                                vpx.MIN_BITRATE,
                                int(getattr(self, "_webdesk_min_bitrate", vpx.MIN_BITRATE)),
                            )
                            ceil_br = min(
                                vpx.MAX_BITRATE,
                                int(getattr(self, "_webdesk_max_bitrate", vpx.MAX_BITRATE)),
                            )
                            if ceil_br < floor_br:
                                ceil_br = floor_br
                            self._Vp8Encoder__target_bitrate = max(
                                floor_br, min(nominal, ceil_br)
                            )

                def _vpx_encode(
                    self: Any,
                    frame: av.VideoFrame,
                    force_keyframe: bool = False,
                ) -> tuple[list[bytes], int]:
                    assert isinstance(frame, av.VideoFrame)
                    if frame.format.name != "yuv420p":
                        frame = frame.reformat(format="yuv420p")

                    with self._webdesk_lock:
                        desired_qmax = int(getattr(self, "_webdesk_vpx_qmax", 32))
                        desired_br = int(self._Vp8Encoder__target_bitrate)
                        active_br = max(1, int(getattr(self, "_active_bitrate", desired_br)))

                        if self.codec is not None and (
                            frame.width != self.codec.width
                            or frame.height != self.codec.height
                            or desired_qmax != getattr(self, "_active_vpx_qmax", desired_qmax)
                            or abs(desired_br - active_br) / active_br > 0.35
                        ):
                            self.codec = None

                        frame.pict_type = (
                            av.video.frame.PictureType.I
                            if force_keyframe
                            else av.video.frame.PictureType.NONE
                        )

                        if self.codec is None:
                            codec = av.CodecContext.create("libvpx", "w")
                            codec.width = frame.width
                            codec.height = frame.height
                            codec.bit_rate = desired_br
                            codec.pix_fmt = "yuv420p"
                            codec.colorspace = 1
                            codec.gop_size = 120
                            codec.qmin = 4
                            codec.qmax = desired_qmax
                            min_br = max(vpx.MIN_BITRATE, desired_br // 2)
                            codec.options = {
                                "bufsize": str(desired_br),
                                "cpu-used": "-4",
                                "deadline": "realtime",
                                "lag-in-frames": "0",
                                "minrate": str(min_br),
                                "maxrate": str(desired_br),
                                "noise-sensitivity": "0",
                                "overshoot-pct": "25",
                                "static-thresh": "1",
                                "undershoot-pct": "100",
                            }
                            codec.thread_count = vpx.number_of_threads(
                                frame.width * frame.height, multiprocessing.cpu_count()
                            )
                            self.codec = codec
                            self._active_bitrate = desired_br
                            self._active_vpx_qmax = desired_qmax

                        data_to_send = b""
                        for package in self.codec.encode(frame):
                            data_to_send += bytes(package)

                        payloads = self._packetize(data_to_send, self.picture_id)
                        timestamp = vpx.convert_timebase(
                            frame.pts, frame.time_base, vpx.VIDEO_TIME_BASE
                        )
                        self.picture_id = (self.picture_id + 1) % (1 << 15)
                        return payloads, timestamp

                vpx.Vp8Encoder.__init__ = _vpx_init
                vpx.Vp8Encoder.target_bitrate = property(
                    _vpx_get_target_bitrate,
                    _vpx_set_target_bitrate,
                    doc="Target bitrate in bits per second (loss-aware WebDesk REMB clamping).",
                )
                vpx.Vp8Encoder.apply_webdesk_profile = _vpx_apply_webdesk_profile
                vpx.Vp8Encoder.encode = _vpx_encode
                vpx.Vp8Encoder._webdesk_patched = True
        except Exception as exc:
            logger.debug("Failed to configure aiortc VP8 encoder: %s", exc)


def _create_mss() -> Any:
    """Create an mss capture context without triggering mss 10.x deprecation warnings."""
    mss_cls = getattr(mss, "MSS", None)
    if mss_cls is not None:
        return mss_cls()
    return mss.mss()


def compute_target_size(src_width: int, src_height: int, max_width: int) -> tuple[int, int]:
    """Compute proportional even target dimensions (width, height) for YUV420P."""
    if src_width <= 0 or src_height <= 0:
        return (2, 2)

    if src_width > max_width > 0:
        scale = max_width / float(src_width)
        target_w = int(round(src_width * scale))
        target_h = int(round(src_height * scale))
    else:
        target_w = int(src_width)
        target_h = int(src_height)

    # YUV420P requires even width and height.
    target_w = max(2, target_w & ~1)
    target_h = max(2, target_h & ~1)
    return target_w, target_h


class _SharedMonitorGrabber:
    """Ref-counted GDI screen grabber owning a single OS thread for mss handle affinity."""

    def __init__(self, monitor_index: int) -> None:
        self.monitor_index = int(monitor_index)
        self.requested_monitor_index = int(monitor_index)
        self.resolved_monitor_index = 1
        self._state_lock = threading.Lock()
        self._closed = False
        self._resources_closed = False
        self.refcount = 1
        self._cache_ts = float("-inf")
        self._cache_bgra: np.ndarray | None = None
        self._inflight: Future[np.ndarray] | None = None

        self._sct: Any | None = None
        self._monitor_rect: dict[str, int] = {"left": 0, "top": 0, "width": 1280, "height": 720}
        self._virtual_rect: dict[str, int] = {"left": 0, "top": 0, "width": 1280, "height": 720}
        self._monitors_info: list[dict[str, Any]] = []
        # Dedicated single-worker executor ensures mss GDI handles are created, used,
        # and closed on the exact same OS thread without blocking asyncio.
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix=f"webdesk-gdi-mon{self.monitor_index}",
        )

        try:
            self._executor.submit(self._init_capture_worker).result(timeout=5.0)
        except Exception:
            self.close()
            raise

    def _init_capture_worker(self) -> None:
        sct = _create_mss()
        try:
            monitors = sct.monitors
            if not monitors:
                raise RuntimeError("No monitors detected by mss")

            virt = monitors[0]
            self._virtual_rect = {
                "left": int(virt["left"]),
                "top": int(virt["top"]),
                "width": int(virt["width"]),
                "height": int(virt["height"]),
            }

            monitors_list: list[dict[str, Any]] = []
            physical_indices = [0] if len(monitors) == 1 else list(range(1, len(monitors)))
            for i in physical_indices:
                m = monitors[i]
                monitors_list.append(
                    {
                        "index": i,
                        "label": f"Display {i} ({int(m['width'])}×{int(m['height'])})",
                        "left": int(m["left"]),
                        "top": int(m["top"]),
                        "width": int(m["width"]),
                        "height": int(m["height"]),
                        "is_all": False,
                    }
                )
            if len(monitors) > 2:
                monitors_list.append(
                    {
                        "index": 0,
                        "label": f"All Displays ({int(virt['width'])}×{int(virt['height'])})",
                        "left": int(virt["left"]),
                        "top": int(virt["top"]),
                        "width": int(virt["width"]),
                        "height": int(virt["height"]),
                        "is_all": True,
                    }
                )
            self._monitors_info = monitors_list

            idx = self.requested_monitor_index
            if idx == 0 and len(monitors) >= 1:
                resolved_idx = 0
            elif 1 <= idx < len(monitors):
                resolved_idx = idx
            else:
                resolved_idx = 1 if len(monitors) > 1 else 0
            self.resolved_monitor_index = resolved_idx

            mon = monitors[resolved_idx]
            self._monitor_rect = {
                "left": int(mon["left"]),
                "top": int(mon["top"]),
                "width": int(mon["width"]),
                "height": int(mon["height"]),
            }
            self._sct = sct
        except Exception:
            try:
                sct.close()
            except Exception:
                pass
            raise

    def _close_capture_worker(self) -> None:
        if self._sct is not None:
            try:
                self._sct.close()
            except Exception as exc:
                logger.debug("Error closing mss context: %s", exc)
            finally:
                self._sct = None

    @property
    def monitor_rect(self) -> dict[str, int]:
        return dict(self._monitor_rect)

    @property
    def virtual_rect(self) -> dict[str, int]:
        return dict(self._virtual_rect)

    @property
    def monitors_info(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._monitors_info]

    def mark_closed(self) -> None:
        with self._state_lock:
            self._closed = True

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            if self._resources_closed:
                return
            self._resources_closed = True

        close_fut: Future[None] | None = None
        try:
            close_fut = self._executor.submit(self._close_capture_worker)
        except RuntimeError:
            pass

        completed = True
        if close_fut is not None:
            try:
                close_fut.result(timeout=3.0)
            except TimeoutError:
                completed = False
                logger.warning(
                    "Timed out closing GDI capture handle for monitor %d; deferring close on worker thread",
                    self.monitor_index,
                )
            except Exception:
                pass

        try:
            # Never cancel_futures=True here: _close_capture_worker must execute after any active grab.
            self._executor.shutdown(wait=completed, cancel_futures=False)
        finally:
            with self._state_lock:
                self._cache_bgra = None
                self._inflight = None

    def _grab_worker(self) -> np.ndarray:
        with self._state_lock:
            if self._closed or self._sct is None:
                raise MediaStreamError("ScreenVideoTrack is stopped")
            if (
                self._cache_bgra is not None
                and (time.monotonic() - self._cache_ts) <= SHARED_GRAB_CACHE_TTL
            ):
                return self._cache_bgra
            sct = self._sct
            monitor_rect = self._monitor_rect

        shot = sct.grab(monitor_rect)
        bgra = np.asarray(shot)
        try:
            bgra.flags.writeable = False
        except Exception:
            pass

        now = time.monotonic()
        with self._state_lock:
            if self._closed:
                raise MediaStreamError("ScreenVideoTrack is stopped")
            self._cache_bgra = bgra
            self._cache_ts = now
        return bgra

    async def grab_bgra_async(self) -> np.ndarray:
        created_new = False
        with self._state_lock:
            if self._closed:
                raise MediaStreamError("ScreenVideoTrack is stopped")
            if (
                self._cache_bgra is not None
                and (time.monotonic() - self._cache_ts) <= SHARED_GRAB_CACHE_TTL
            ):
                return self._cache_bgra
            if self._inflight is not None and not self._inflight.done():
                fut = self._inflight
            else:
                try:
                    fut = self._executor.submit(self._grab_worker)
                except RuntimeError as exc:
                    raise MediaStreamError("ScreenVideoTrack is stopped") from exc
                self._inflight = fut
                created_new = True

        if created_new:
            def _clear_inflight(done_fut: Future[np.ndarray]) -> None:
                with self._state_lock:
                    if self._inflight is done_fut:
                        self._inflight = None

            fut.add_done_callback(_clear_inflight)

        # Retrieve any exception on the wrapper future so cancelling a shielded caller
        # never emits "Future exception was never retrieved".
        wrapped = asyncio.wrap_future(fut)
        wrapped.add_done_callback(lambda f: None if f.cancelled() else f.exception())

        try:
            return await asyncio.shield(wrapped)
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            with self._state_lock:
                is_closed = self._closed
            if is_closed and (cur is None or not getattr(cur, "cancelling", lambda: 0)()):
                raise MediaStreamError("ScreenVideoTrack is stopped") from None
            raise


def acquire_shared_grabber(monitor_index: int) -> _SharedMonitorGrabber:
    """Acquire (or create) a shared ref-counted GDI grabber keyed by resolved monitor index."""
    key = int(monitor_index)
    with _GRABBERS_LOCK:
        existing = _SHARED_GRABBERS.get(key)
        if existing is not None:
            existing.refcount += 1
            return existing

    new_grabber = _SharedMonitorGrabber(key)
    resolved_key = new_grabber.resolved_monitor_index
    duplicate = False
    with _GRABBERS_LOCK:
        existing = _SHARED_GRABBERS.get(resolved_key)
        if existing is not None:
            existing.refcount += 1
            chosen = existing
            duplicate = True
        else:
            _SHARED_GRABBERS[resolved_key] = new_grabber
            chosen = new_grabber

    if duplicate:
        new_grabber.close()
    return chosen


def release_shared_grabber(monitor_index: int, grabber: _SharedMonitorGrabber) -> None:
    """Release a shared grabber and shut down GDI resources outside _GRABBERS_LOCK at refcount 0."""
    key = int(monitor_index)
    should_close = False
    with _GRABBERS_LOCK:
        grabber.refcount -= 1
        if grabber.refcount <= 0:
            grabber.refcount = 0
            grabber.mark_closed()
            if _SHARED_GRABBERS.get(key) is grabber:
                del _SHARED_GRABBERS[key]
            should_close = True

    if should_close:
        grabber.close()


class ScreenVideoTrack(VideoStreamTrack):
    """WebRTC video track sharing a ref-counted GDI grabber with per-track reformatting."""

    kind = "video"

    def __init__(self, quality: str = "high", monitor_index: int = 1) -> None:
        super().__init__()
        if quality not in QUALITY_PRESETS:
            raise ValueError(
                f"Unknown quality preset {quality!r}; expected one of {tuple(QUALITY_PRESETS)}"
            )

        configure_high_bitrate_codecs()

        self._lock = threading.RLock()
        self._quality = quality
        self._max_width = QUALITY_PRESETS[quality]["max_width"]
        self._fps = QUALITY_PRESETS[quality]["fps"]
        self._bitrate = QUALITY_PRESETS[quality]["bitrate"]
        self._requested_monitor_index = int(monitor_index)
        self._grabber_key = self._requested_monitor_index
        self._active_monitor_index = 1
        self._stopped = False

        self._grabber: _SharedMonitorGrabber | None = None
        self._reformat_executor: ThreadPoolExecutor | None = None
        self._monitor_rect: dict[str, int] = {"left": 0, "top": 0, "width": 1280, "height": 720}
        self._virtual_rect: dict[str, int] = {"left": 0, "top": 0, "width": 1280, "height": 720}

        try:
            grabber = acquire_shared_grabber(self._requested_monitor_index)
            self._grabber = grabber
            self._grabber_key = grabber.resolved_monitor_index
            self._active_monitor_index = grabber.resolved_monitor_index
            self._monitor_rect = grabber.monitor_rect
            self._virtual_rect = grabber.virtual_rect
            self._reformat_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="webdesk-reformat",
            )
        except Exception:
            self.stop()
            raise

    @property
    def monitor_rect(self) -> dict[str, int]:
        """Return a copy of the captured monitor rectangle {left, top, width, height}."""
        with self._lock:
            return dict(self._monitor_rect)

    @property
    def virtual_rect(self) -> dict[str, int]:
        """Return a copy of the full virtual desktop rectangle {left, top, width, height}."""
        with self._lock:
            return dict(self._virtual_rect)

    @property
    def monitor_index(self) -> int:
        """Return the active resolved monitor index (0 = all displays, 1..N = physical)."""
        with self._lock:
            return self._active_monitor_index

    def monitors_info(self) -> list[dict[str, Any]]:
        """Return metadata for available host displays."""
        with self._lock:
            grabber = self._grabber
        if grabber is None:
            return []
        return grabber.monitors_info

    def set_monitor(self, monitor_index: int) -> dict[str, Any]:
        """Switch capture monitor live without tearing down the WebRTC session."""
        req_idx = int(monitor_index)
        new_grabber = acquire_shared_grabber(req_idx)
        new_key = new_grabber.resolved_monitor_index
        old_grabber: _SharedMonitorGrabber | None = None
        old_key = new_key

        with self._lock:
            if self._stopped:
                should_release_new = True
            else:
                should_release_new = False
                old_grabber = self._grabber
                old_key = self._grabber_key
                self._grabber = new_grabber
                self._grabber_key = new_key
                self._requested_monitor_index = req_idx
                self._active_monitor_index = new_key
                self._monitor_rect = new_grabber.monitor_rect
                self._virtual_rect = new_grabber.virtual_rect

        if should_release_new:
            release_shared_grabber(new_key, new_grabber)
            raise MediaStreamError("ScreenVideoTrack is stopped")

        if old_grabber is not None:
            release_shared_grabber(old_key, old_grabber)

        info = self.screen_info()
        logger.info(
            "Switched capture monitor to index %s (%sx%s)",
            info["monitor"],
            info["monitor_width"],
            info["monitor_height"],
        )
        return info

    @property
    def quality(self) -> str:
        with self._lock:
            return self._quality

    @property
    def fps(self) -> int:
        with self._lock:
            return self._fps

    @property
    def max_width(self) -> int:
        with self._lock:
            return self._max_width

    @property
    def bitrate(self) -> int:
        with self._lock:
            return self._bitrate

    def encoder_settings(self) -> dict[str, int]:
        """Return active WebDesk encoder tuning parameters for H.264/VP8."""
        with self._lock:
            preset = self._quality
            bitrate = self._bitrate
            fps = self._fps
        tuning = QUALITY_ENCODER_TUNING[preset]
        return {
            "bitrate": bitrate,
            "fps": fps,
            "min_bitrate": tuning["min_bitrate"],
            "max_bitrate": tuning["max_bitrate"],
            "crf": tuning["crf"],
            "vpx_qmax": tuning["vpx_qmax"],
        }

    def screen_info(self) -> dict[str, Any]:
        """Return current stream dimensions, FPS, bitrate, preset, monitor, and display list."""
        with self._lock:
            preset = self._quality
            max_width = self._max_width
            fps = self._fps
            bitrate = self._bitrate
            active_monitor = self._active_monitor_index
            mon_rect = dict(self._monitor_rect)
            grabber = self._grabber

        monitors_list = grabber.monitors_info if grabber is not None else []
        target_w, target_h = compute_target_size(
            mon_rect["width"],
            mon_rect["height"],
            max_width,
        )
        return {
            "width": target_w,
            "height": target_h,
            "fps": fps,
            "bitrate": bitrate,
            "preset": preset,
            "monitor": active_monitor,
            "monitors": monitors_list,
            "monitor_width": mon_rect["width"],
            "monitor_height": mon_rect["height"],
        }

    def set_quality(self, preset: str) -> dict[str, Any]:
        """Switch capture resolution, FPS, and bitrate preset live without tearing down WebRTC."""
        if preset not in QUALITY_PRESETS:
            raise ValueError(
                f"Unknown quality preset {preset!r}; expected one of {tuple(QUALITY_PRESETS)}"
            )
        cfg = QUALITY_PRESETS[preset]
        with self._lock:
            self._quality = preset
            self._max_width = cfg["max_width"]
            self._fps = cfg["fps"]
            self._bitrate = cfg["bitrate"]
        info = self.screen_info()
        logger.info("Updated capture quality preset to %s (%sx%s @ %sfps)", preset, info["width"], info["height"], info["fps"])
        return info

    def _reformat_bgra(self, bgra: np.ndarray, max_width: int) -> av.VideoFrame:
        if self._stopped:
            raise MediaStreamError("ScreenVideoTrack is stopped")

        frame = av.VideoFrame.from_ndarray(bgra, format="bgra")
        target_w, target_h = compute_target_size(frame.width, frame.height, max_width)
        dst_cs = av.video.reformatter.Colorspace.ITU709
        if target_w == frame.width and target_h == frame.height:
            return frame.reformat(format="yuv420p", dst_colorspace=dst_cs)
        return frame.reformat(
            width=target_w,
            height=target_h,
            format="yuv420p",
            interpolation="AREA",
            dst_colorspace=dst_cs,
        )

    async def next_timestamp(self) -> tuple[int, fractions.Fraction]:
        """Pace video frames cleanly according to the active target FPS."""
        if self.readyState != "live" or self._stopped:
            raise MediaStreamError

        with self._lock:
            fps = max(1, self._fps)

        step = int(round(VIDEO_CLOCK_RATE / fps))
        now = time.monotonic()

        if hasattr(self, "_timestamp"):
            self._timestamp += step
            target_time = self._start + (self._timestamp / VIDEO_CLOCK_RATE)
            wait = target_time - now
            if wait > 0:
                await asyncio.sleep(wait)
            elif wait < -(2.0 / fps):
                # Resync monotonic PTS after a stall without breaking monotonicity.
                elapsed_pts = int((now - self._start) * VIDEO_CLOCK_RATE)
                if elapsed_pts > self._timestamp:
                    self._timestamp = elapsed_pts
        else:
            self._start = now
            self._timestamp = 0

        return self._timestamp, VIDEO_TIME_BASE

    async def recv(self) -> av.VideoFrame:
        """Capture and encode-prepare the next YUV420P video frame."""
        pts, time_base = await self.next_timestamp()
        with self._lock:
            if self.readyState != "live" or self._stopped or self._grabber is None:
                raise MediaStreamError
            grabber = self._grabber

        bgra = await grabber.grab_bgra_async()

        with self._lock:
            if self.readyState != "live" or self._stopped or self._reformat_executor is None:
                raise MediaStreamError
            reformat_executor = self._reformat_executor
            max_width = self._max_width

        loop = asyncio.get_running_loop()
        try:
            frame = await loop.run_in_executor(
                reformat_executor,
                self._reformat_bgra,
                bgra,
                max_width,
            )
        except RuntimeError as exc:
            raise MediaStreamError("ScreenVideoTrack is stopped") from exc
        frame.pts = pts
        frame.time_base = time_base
        return frame

    def stop(self) -> None:
        """Stop capturing, release the shared grabber, and shut down the reformat executor."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            grabber = self._grabber
            grabber_key = self._grabber_key
            self._grabber = None
            reformat_executor = self._reformat_executor
            self._reformat_executor = None

        try:
            super().stop()
        except Exception:
            pass

        if grabber is not None:
            release_shared_grabber(grabber_key, grabber)
        if reformat_executor is not None:
            reformat_executor.shutdown(wait=True, cancel_futures=True)
