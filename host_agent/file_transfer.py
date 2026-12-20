"""Bidirectional file browser and chunked transfer engine over WebRTC DataChannel 'files'."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import re
import shutil
import sys
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

logger = logging.getLogger(__name__)

MAX_FILE_TRANSFER_BYTES = 512 * 1024 * 1024  # 512 MB
# Keep framed packet (16-byte transfer_id + chunk) <= 65536 aiortc/SCTP default limit.
FILE_CHUNK_SIZE = 49152  # 48 KB -> 49168 bytes framed
TRANSFER_ID_LEN = 16
MAX_UPLOAD_CHUNK_BYTES = 65536 - TRANSFER_ID_LEN  # 65520 bytes
BUFFER_HIGH_WATER = 512 * 1024  # 512 KB
MAX_DIR_ENTRIES = 500
MAX_CONCURRENT_TRANSFERS = 2
_DISK_SAFETY_MARGIN = 4 * 1024 * 1024  # 4 MB
_MAX_FILENAME_LEN = 180

DISABLED_FS_MESSAGE = "Truyền file đang bị tắt trên máy Host."
DISABLED_TRANSFER_MESSAGE = "Truyền file đã bị tắt trên máy Host."
ACCESS_DENIED_MESSAGE = "Access denied: path outside allowed transfer folders"

_TRANSFER_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_INVALID_FILENAME_CHARS_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_WINDOWS_RESERVED_RE = re.compile(
    r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9]|LPT[1-9])$",
    re.IGNORECASE,
)
_PART_FILE_RE = re.compile(r"^\..+\.[0-9a-f]{16}\.part$")
_ALWAYS_BLOCKED_DIR_NAMES = frozenset({".ssh", ".gnupg", ".aws", ".kube"})


def sanitize_filename(raw_name: str) -> str:
    """Sanitize a viewer-supplied filename against traversal, reserved names, and illegal chars."""
    if not isinstance(raw_name, str):
        raise ValueError("Invalid filename")

    normalized = raw_name.replace("\\", "/")
    base = normalized.rsplit("/", 1)[-1]
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("", base).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        raise ValueError("Invalid filename")

    stem_head = cleaned.split(".", 1)[0].rstrip(" .")
    if _WINDOWS_RESERVED_RE.fullmatch(stem_head):
        cleaned = f"file_{cleaned}"

    if len(cleaned) > _MAX_FILENAME_LEN:
        dot_idx = cleaned.rfind(".")
        if dot_idx > 0:
            ext = cleaned[dot_idx:][:32]
            stem = cleaned[:dot_idx][: max(1, _MAX_FILENAME_LEN - len(ext))].rstrip(" .")
            cleaned = f"{stem}{ext}" if stem else f"file{ext}"
        else:
            cleaned = cleaned[:_MAX_FILENAME_LEN].rstrip(" .")

    cleaned = cleaned.strip(" .")
    if not cleaned or cleaned in (".", ".."):
        raise ValueError("Invalid filename")
    return cleaned


def _get_windows_drives(*, exclude_system_drive: bool = False) -> list[dict[str, str]]:
    """List ready Windows drive letters via kernel32.GetLogicalDrives bitmask."""
    if sys.platform != "win32":
        return []
    drives: list[dict[str, str]] = []
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetLogicalDrives.argtypes = []
        kernel32.GetLogicalDrives.restype = ctypes.c_uint32
        bitmask = int(kernel32.GetLogicalDrives())
    except Exception:
        return []

    sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\/").upper()
    for idx in range(26):
        if bitmask & (1 << idx):
            letter = chr(ord("A") + idx)
            label = f"{letter}:"
            if exclude_system_drive and label.upper() == sys_drive:
                continue
            drives.append({"label": label, "path": f"{label}\\"})
    return drives


def _norm_key(path: Path) -> str:
    return os.path.normcase(str(path))


def get_allowed_roots(
    default_dir: Path,
    allowed_roots: Sequence[Path] | None = None,
) -> list[tuple[str, Path]]:
    """Return sandboxed (label, resolved_path) roots permitted for remote file browsing/transfer."""
    resolved_default = Path(default_dir).expanduser().resolve()
    roots: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def _add(label: str, path: Path, *, require_exists: bool = True) -> None:
        try:
            resolved = path.expanduser().resolve()
            if require_exists and not resolved.is_dir():
                return
        except OSError:
            return
        key = _norm_key(resolved)
        if key in seen:
            return
        seen.add(key)
        roots.append((label, resolved))

    _add("Transfers", resolved_default, require_exists=False)

    if allowed_roots is not None:
        for extra in allowed_roots:
            extra_path = Path(extra)
            _add(extra_path.name or str(extra_path), extra_path, require_exists=False)
        return roots

    home = Path.home()
    for label in ("Downloads", "Desktop", "Documents", "Pictures", "Videos"):
        _add(label, home / label, require_exists=True)

    for drive in _get_windows_drives(exclude_system_drive=True):
        _add(drive["label"], Path(drive["path"]), require_exists=True)

    return roots


def _get_env_sensitive_dirs() -> list[Path]:
    dirs: list[Path] = []
    for env_name in ("APPDATA", "LOCALAPPDATA"):
        raw = os.environ.get(env_name)
        if raw and raw.strip():
            try:
                dirs.append(Path(raw.strip()).expanduser().resolve())
            except OSError:
                continue
    return dirs


def _get_always_blocked_dirs() -> list[Path]:
    blocked: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata and appdata.strip():
        base = Path(appdata.strip()).expanduser()
        blocked.append(base / "WebDesk")
        blocked.append(base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup")
    program_data = os.environ.get("ProgramData")
    if program_data and program_data.strip():
        blocked.append(
            Path(program_data.strip()).expanduser()
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / "Startup"
        )
    out: list[Path] = []
    for path in blocked:
        try:
            out.append(path.resolve())
        except OSError:
            continue
    return out


def _is_sensitive_blocked_path(resolved_path: Path, matched_root: Path | None = None) -> bool:
    """Return True if resolved_path touches OS credentials, Startup, host config, or appdata."""
    lowered_parts = [p.lower() for p in resolved_path.parts]
    for part in lowered_parts:
        if part in _ALWAYS_BLOCKED_DIR_NAMES:
            return True

    # Explicit Startup & host config dirs are always denied unconditionally.
    for blocked in _get_always_blocked_dirs():
        if resolved_path.is_relative_to(blocked):
            return True

    for env_dir in _get_env_sensitive_dirs():
        if resolved_path.is_relative_to(env_dir):
            # Allow only when a caller explicitly rooted the sandbox strictly inside env_dir
            # (e.g. pytest tmp_path under %LOCALAPPDATA%\Temp). Never allow broad ancestors.
            if (
                matched_root is not None
                and matched_root.is_relative_to(env_dir)
                and matched_root != env_dir
            ):
                continue
            return True

    return False


def _has_symlink_escape(raw_path: Path, root_path: Path) -> bool:
    """Return True if raw_path or any ancestor up to root_path is a symlink."""
    try:
        current = raw_path.expanduser()
        if not current.is_absolute():
            current = current.absolute()
        if current.is_symlink():
            return True
        root_norm = _norm_key(root_path)
        for parent in current.parents:
            if _norm_key(parent) == root_norm:
                break
            if parent.is_symlink():
                return True
    except OSError:
        return True
    return False


def _validate_sandbox_path(
    raw_path: str | Path,
    default_dir: Path,
    allowed_roots: Sequence[Path] | None = None,
) -> Path:
    """Validate that raw_path resolves strictly inside an allowed non-sensitive root."""
    candidate = Path(str(raw_path).strip()).expanduser()
    resolved = candidate.resolve()

    roots = get_allowed_roots(default_dir, allowed_roots)
    matched_root: Path | None = None
    for _label, root_path in roots:
        if resolved.is_relative_to(root_path):
            matched_root = root_path
            break

    if matched_root is None:
        raise PermissionError(ACCESS_DENIED_MESSAGE)

    if _has_symlink_escape(candidate, matched_root):
        raise PermissionError(ACCESS_DENIED_MESSAGE)

    if _is_sensitive_blocked_path(resolved, matched_root=matched_root):
        raise PermissionError(ACCESS_DENIED_MESSAGE)

    return resolved


def _serialize_roots(default_dir: Path, allowed_roots: Sequence[Path] | None = None) -> list[dict[str, str]]:
    resolved_default = Path(default_dir).expanduser().resolve()
    default_key = _norm_key(resolved_default)
    out: list[dict[str, str]] = []
    for label, root_path in get_allowed_roots(default_dir, allowed_roots):
        try:
            if _has_symlink_escape(root_path, root_path):
                continue
            if _is_sensitive_blocked_path(root_path, matched_root=root_path):
                continue
            if _norm_key(root_path) == default_key:
                if not root_path.exists() or root_path.is_dir():
                    out.append({"label": label, "path": str(root_path)})
            elif root_path.is_dir():
                out.append({"label": label, "path": str(root_path)})
        except OSError:
            continue
    return out


def _list_directory_sync(
    raw_path: str | None,
    default_dir: Path,
    allowed_roots: Sequence[Path] | None = None,
) -> dict[str, Any]:
    resolved_default = Path(default_dir).expanduser().resolve()
    if raw_path is None or not str(raw_path).strip():
        target = _validate_sandbox_path(resolved_default, default_dir, allowed_roots)
    else:
        target = _validate_sandbox_path(raw_path, default_dir, allowed_roots)

    if _norm_key(target) == _norm_key(resolved_default) and not target.exists():
        target.mkdir(parents=True, exist_ok=True)
    if not target.is_dir():
        raise NotADirectoryError(f"Directory not found: {target}")

    entries: list[dict[str, Any]] = []
    with os.scandir(target) as it:
        for entry in it:
            if _PART_FILE_RE.fullmatch(entry.name):
                continue
            try:
                if entry.is_symlink():
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                st = entry.stat(follow_symlinks=False)
                size = 0 if is_dir else int(st.st_size)
                mtime = float(st.st_mtime)
            except OSError:
                continue
            entries.append(
                {
                    "name": entry.name,
                    "path": str(target / entry.name),
                    "is_dir": is_dir,
                    "size": size,
                    "mtime": mtime,
                }
            )

    entries.sort(key=lambda item: (0 if item["is_dir"] else 1, item["name"].lower()))
    truncated = len(entries) > MAX_DIR_ENTRIES
    if truncated:
        entries = entries[:MAX_DIR_ENTRIES]

    parent: str | None = None
    candidate_parent = target.parent
    if candidate_parent != target:
        try:
            _validate_sandbox_path(candidate_parent, default_dir, allowed_roots)
            parent = str(candidate_parent)
        except (PermissionError, OSError):
            parent = None

    return {
        "type": "fs_list_result",
        "path": str(target),
        "parent": parent,
        "roots": _serialize_roots(default_dir, allowed_roots),
        "entries": entries,
        "truncated": truncated,
    }


def _finalize_upload_file(part_path: Path, dest_dir: Path, safe_name: str) -> Path:
    """Atomically place part_path into dest_dir without overwriting any existing file."""
    dot_idx = safe_name.rfind(".")
    if dot_idx > 0:
        stem = safe_name[:dot_idx]
        ext = safe_name[dot_idx:]
    else:
        stem = safe_name
        ext = ""

    attempt = 0
    while attempt <= 10_000:
        candidate_name = safe_name if attempt == 0 else f"{stem} ({attempt}){ext}"
        candidate = dest_dir / candidate_name
        try:
            with open(candidate, "xb"):
                pass
        except FileExistsError:
            attempt += 1
            continue

        try:
            os.replace(part_path, candidate)
            return candidate
        except Exception:
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    raise RuntimeError("Too many filename collisions in destination directory")


class FileChannelController:
    """Control handle returned by attach_file_channel for live host policy updates."""

    def __init__(self, notify_enabled_changed_fn: Callable[[], None]) -> None:
        self._notify_enabled_changed_fn = notify_enabled_changed_fn

    def notify_enabled_changed(self) -> None:
        """Push updated fs_status to the viewer and abort active transfers when disabled."""
        self._notify_enabled_changed_fn()


@dataclass
class _UploadMeta:
    transfer_id: str
    expected_size: int
    received: int = 0
    cancelled: bool = False
    safe_name: str = ""
    dest_dir: Path | None = None
    part_path: Path | None = None


@dataclass
class _IOHandle:
    handle: IO[bytes]
    part_path: Path
    dest_dir: Path
    safe_name: str


def attach_file_channel(
    channel: Any,
    *,
    is_enabled_fn: Callable[[], bool],
    default_dir: Path | str,
    allowed_roots: Sequence[Path | str] | None = None,
    on_transfer_event: Callable[[dict[str, Any]], None] | None = None,
) -> FileChannelController:
    """Wire WebRTC 'files' DataChannel to sandboxed host file browsing and non-blocking IO."""
    resolved_default_dir = Path(default_dir).expanduser()
    resolved_allowed_roots: list[Path] | None = (
        [Path(p).expanduser() for p in allowed_roots] if allowed_roots is not None else None
    )

    io_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="webdesk-fileio")
    # Exclusively mutated on io_executor worker thread.
    io_handles: dict[str, _IOHandle] = {}

    active_uploads: dict[str, _UploadMeta] = {}
    downloads: dict[str, asyncio.Task[None]] = {}
    bg_tasks: set[asyncio.Task[None]] = set()
    upload_queue: asyncio.Queue[tuple[Any, ...]] | None = None
    upload_worker_task: asyncio.Task[None] | None = None
    closed = False
    executor_shutdown_requested = False

    def _safe_enabled() -> bool:
        try:
            return bool(is_enabled_fn())
        except Exception:
            return False

    def _is_open() -> bool:
        return (not closed) and getattr(channel, "readyState", None) == "open"

    def _send_json(payload: dict[str, Any]) -> None:
        if not _is_open():
            return
        try:
            channel.send(json.dumps(payload))
        except Exception as exc:
            logger.debug("Failed to send JSON on files DataChannel: %s", exc)

    def _emit_event(event: dict[str, Any]) -> None:
        if on_transfer_event is None:
            return
        try:
            on_transfer_event(event)
        except Exception as exc:
            logger.debug("on_transfer_event callback error: %s", exc)

    def _send_status() -> None:
        enabled = _safe_enabled()
        _send_json(
            {
                "type": "fs_status",
                "enabled": enabled,
                "default_dir": str(resolved_default_dir),
                "max_file_bytes": MAX_FILE_TRANSFER_BYTES,
            }
        )
        if enabled and _is_open():
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return

            async def _push_status_roots() -> None:
                roots = await asyncio.to_thread(
                    _serialize_roots,
                    resolved_default_dir,
                    resolved_allowed_roots,
                )
                if _is_open() and _safe_enabled():
                    _send_json(
                        {
                            "type": "fs_status",
                            "enabled": True,
                            "default_dir": str(resolved_default_dir),
                            "max_file_bytes": MAX_FILE_TRANSFER_BYTES,
                            "roots": roots,
                        }
                    )

            _spawn_task(_push_status_roots())

    def _spawn_task(coro: Any) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)
        return task

    def _shutdown_executor_soon() -> None:
        nonlocal executor_shutdown_requested
        if executor_shutdown_requested:
            return
        executor_shutdown_requested = True
        try:
            io_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    # ---- Disk I/O helpers executed strictly on io_executor ----

    def _io_open_upload(
        tid: str,
        raw_target_dir: str | None,
        raw_name: str,
        size: int,
        other_reserved: int,
    ) -> tuple[str, Path, Path]:
        resolved_default = resolved_default_dir.expanduser().resolve()
        if raw_target_dir is None or not str(raw_target_dir).strip():
            dest_dir = _validate_sandbox_path(
                resolved_default,
                resolved_default_dir,
                resolved_allowed_roots,
            )
        else:
            dest_dir = _validate_sandbox_path(
                raw_target_dir,
                resolved_default_dir,
                resolved_allowed_roots,
            )

        if _norm_key(dest_dir) == _norm_key(resolved_default) and not dest_dir.exists():
            dest_dir.mkdir(parents=True, exist_ok=True)
        if not dest_dir.is_dir():
            raise NotADirectoryError(f"Destination directory not found: {dest_dir}")

        free_bytes = shutil.disk_usage(dest_dir).free
        if free_bytes < size + other_reserved + _DISK_SAFETY_MARGIN:
            raise OSError("Insufficient free disk space on host")

        safe_name = sanitize_filename(raw_name)
        part_path = dest_dir / f".{safe_name}.{tid}.part"
        # Exclusive create prevents following/truncating any pre-existing symlink or file.
        fh = open(part_path, "xb")
        io_handles[tid] = _IOHandle(
            handle=fh,
            part_path=part_path,
            dest_dir=dest_dir,
            safe_name=safe_name,
        )
        return safe_name, dest_dir, part_path

    def _io_write_chunk(tid: str, chunk: bytes) -> None:
        entry = io_handles.get(tid)
        if entry is None:
            return
        entry.handle.write(chunk)

    def _io_cleanup_upload(tid: str, fallback_part_path: Path | None = None) -> None:
        entry = io_handles.pop(tid, None)
        part_path = fallback_part_path
        if entry is not None:
            part_path = entry.part_path
            try:
                entry.handle.close()
            except Exception:
                pass
        if part_path is not None:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _io_finalize_upload(tid: str) -> tuple[Path, Path]:
        entry = io_handles.pop(tid, None)
        if entry is None:
            raise RuntimeError("Upload handle missing")
        try:
            entry.handle.close()
        except Exception:
            try:
                entry.part_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        try:
            final_path = _finalize_upload_file(entry.part_path, entry.dest_dir, entry.safe_name)
            return final_path, entry.dest_dir
        except Exception:
            try:
                entry.part_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _io_cleanup_all(known_part_paths: list[Path]) -> None:
        tids = list(io_handles.keys())
        for tid in tids:
            _io_cleanup_upload(tid)
        for p in known_part_paths:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def _ensure_upload_worker() -> asyncio.Queue[tuple[Any, ...]]:
        nonlocal upload_queue, upload_worker_task
        if upload_queue is None:
            upload_queue = asyncio.Queue()
        if upload_worker_task is None or upload_worker_task.done():
            upload_worker_task = asyncio.create_task(_upload_worker())
        return upload_queue

    async def _upload_worker() -> None:
        assert upload_queue is not None
        loop = asyncio.get_running_loop()
        while True:
            item = await upload_queue.get()
            op = item[0]
            try:
                if op == "start":
                    tid, raw_target_dir, raw_name, size, other_reserved, meta = item[1:]
                    if closed or meta.cancelled or not _safe_enabled():
                        active_uploads.pop(tid, None)
                        continue
                    try:
                        safe_name, dest_dir, part_path = await loop.run_in_executor(
                            io_executor,
                            _io_open_upload,
                            tid,
                            raw_target_dir,
                            raw_name,
                            size,
                            other_reserved,
                        )
                    except (ValueError, PermissionError, OSError) as exc:
                        active_uploads.pop(tid, None)
                        if not meta.cancelled and _is_open():
                            _send_json(
                                {
                                    "type": "transfer_error",
                                    "transfer_id": tid,
                                    "direction": "upload",
                                    "message": str(exc),
                                }
                            )
                        continue

                    if closed or meta.cancelled or not _safe_enabled():
                        await loop.run_in_executor(io_executor, _io_cleanup_upload, tid, part_path)
                        active_uploads.pop(tid, None)
                        continue

                    meta.safe_name = safe_name
                    meta.dest_dir = dest_dir
                    meta.part_path = part_path
                    _send_json(
                        {
                            "type": "upload_ready",
                            "transfer_id": tid,
                            "name": safe_name,
                            "target_dir": str(dest_dir),
                        }
                    )

                elif op == "chunk":
                    tid, chunk, meta = item[1:]
                    if closed or meta.cancelled:
                        continue
                    if not _safe_enabled():
                        meta.cancelled = True
                        active_uploads.pop(tid, None)
                        await loop.run_in_executor(
                            io_executor, _io_cleanup_upload, tid, meta.part_path
                        )
                        _send_json(
                            {
                                "type": "transfer_error",
                                "transfer_id": tid,
                                "direction": "upload",
                                "message": DISABLED_TRANSFER_MESSAGE,
                            }
                        )
                        continue
                    try:
                        await loop.run_in_executor(io_executor, _io_write_chunk, tid, chunk)
                    except OSError as exc:
                        meta.cancelled = True
                        active_uploads.pop(tid, None)
                        await loop.run_in_executor(
                            io_executor, _io_cleanup_upload, tid, meta.part_path
                        )
                        _send_json(
                            {
                                "type": "transfer_error",
                                "transfer_id": tid,
                                "direction": "upload",
                                "message": f"Failed writing upload chunk: {exc}",
                            }
                        )

                elif op == "end":
                    tid, meta = item[1:]
                    if closed or meta.cancelled:
                        await loop.run_in_executor(
                            io_executor, _io_cleanup_upload, tid, meta.part_path
                        )
                        active_uploads.pop(tid, None)
                        continue
                    if not _safe_enabled():
                        meta.cancelled = True
                        active_uploads.pop(tid, None)
                        await loop.run_in_executor(
                            io_executor, _io_cleanup_upload, tid, meta.part_path
                        )
                        _send_json(
                            {
                                "type": "transfer_error",
                                "transfer_id": tid,
                                "direction": "upload",
                                "message": DISABLED_TRANSFER_MESSAGE,
                            }
                        )
                        continue
                    try:
                        final_path, dest_dir = await loop.run_in_executor(
                            io_executor, _io_finalize_upload, tid
                        )
                    except Exception as exc:
                        active_uploads.pop(tid, None)
                        _send_json(
                            {
                                "type": "transfer_error",
                                "transfer_id": tid,
                                "direction": "upload",
                                "message": f"Failed finalizing upload: {exc}",
                            }
                        )
                        continue

                    active_uploads.pop(tid, None)
                    logger.info("File upload completed (%s, %d bytes)", tid, meta.received)
                    _emit_event(
                        {
                            "direction": "upload",
                            "transfer_id": tid,
                            "name": final_path.name,
                            "path": str(final_path),
                            "dir": str(dest_dir),
                            "size": meta.received,
                        }
                    )
                    _send_json(
                        {
                            "type": "upload_complete",
                            "transfer_id": tid,
                            "saved_name": final_path.name,
                            "path": str(final_path),
                            "dir": str(dest_dir),
                            "size": meta.received,
                        }
                    )

                elif op == "cleanup":
                    tid, part_path = item[1:]
                    await loop.run_in_executor(io_executor, _io_cleanup_upload, tid, part_path)

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Unexpected upload worker error (%s): %s", op, exc)
            finally:
                upload_queue.task_done()

    def _enqueue_cleanup(tid: str, part_path: Path | None) -> None:
        if closed:
            return
        q = _ensure_upload_worker()
        q.put_nowait(("cleanup", tid, part_path))

    def _abort_all_for_disabled() -> None:
        for tid in list(downloads.keys()):
            dl_task = downloads.pop(tid, None)
            if dl_task is not None:
                dl_task.cancel()
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "download",
                    "message": DISABLED_TRANSFER_MESSAGE,
                }
            )

        for tid in list(active_uploads.keys()):
            meta = active_uploads.pop(tid, None)
            if meta is None:
                continue
            meta.cancelled = True
            _enqueue_cleanup(tid, meta.part_path)
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": DISABLED_TRANSFER_MESSAGE,
                }
            )

    def _notify_enabled_changed() -> None:
        _send_status()
        if not _safe_enabled():
            _abort_all_for_disabled()

    async def _handle_fs_list(raw_path: str | None) -> None:
        if not _safe_enabled():
            _send_json(
                {
                    "type": "fs_error",
                    "code": "disabled",
                    "message": DISABLED_FS_MESSAGE,
                }
            )
            return
        try:
            result = await asyncio.to_thread(
                _list_directory_sync,
                raw_path,
                resolved_default_dir,
                resolved_allowed_roots,
            )
        except (PermissionError, FileNotFoundError, NotADirectoryError, OSError) as exc:
            roots = await asyncio.to_thread(
                _serialize_roots,
                resolved_default_dir,
                resolved_allowed_roots,
            )
            if _is_open():
                _send_json(
                    {
                        "type": "fs_error",
                        "code": "io_error",
                        "message": str(exc),
                        "roots": roots,
                    }
                )
            return
        if _is_open():
            _send_json(result)

    def _handle_upload_start(data: dict[str, Any]) -> None:
        tid = str(data.get("transfer_id") or "")
        if not _safe_enabled():
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": DISABLED_FS_MESSAGE,
                }
            )
            return

        if not _TRANSFER_ID_RE.fullmatch(tid) or tid in active_uploads or tid in downloads:
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": "Invalid or duplicate transfer_id",
                }
            )
            return

        if len(active_uploads) + len(downloads) >= MAX_CONCURRENT_TRANSFERS:
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": f"Too many concurrent transfers (max {MAX_CONCURRENT_TRANSFERS})",
                }
            )
            return

        raw_size = data.get("size")
        if isinstance(raw_size, bool):
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": "Invalid file size",
                }
            )
            return
        try:
            size = int(raw_size)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": "Invalid file size",
                }
            )
            return

        if size < 0 or size > MAX_FILE_TRANSFER_BYTES:
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": f"File size exceeds limit ({MAX_FILE_TRANSFER_BYTES} bytes)",
                }
            )
            return

        other_reserved = sum(
            max(0, u.expected_size - u.received)
            for u in active_uploads.values()
            if not u.cancelled
        )
        meta = _UploadMeta(transfer_id=tid, expected_size=size)
        active_uploads[tid] = meta
        raw_target_dir = data.get("target_dir")
        target_dir_str = str(raw_target_dir) if raw_target_dir is not None else None
        raw_name = str(data.get("name") or "")

        q = _ensure_upload_worker()
        q.put_nowait(("start", tid, target_dir_str, raw_name, size, other_reserved, meta))

    def _handle_binary_chunk(raw_message: bytes | bytearray | memoryview) -> None:
        buf = bytes(raw_message)
        if len(buf) < TRANSFER_ID_LEN:
            return
        try:
            tid = buf[:TRANSFER_ID_LEN].decode("ascii", errors="strict")
        except UnicodeDecodeError:
            return
        if not _TRANSFER_ID_RE.fullmatch(tid):
            return

        meta = active_uploads.get(tid)
        if meta is None or meta.cancelled:
            return

        if not _safe_enabled():
            meta.cancelled = True
            active_uploads.pop(tid, None)
            _enqueue_cleanup(tid, meta.part_path)
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": DISABLED_TRANSFER_MESSAGE,
                }
            )
            return

        chunk = buf[TRANSFER_ID_LEN:]
        if len(chunk) > MAX_UPLOAD_CHUNK_BYTES:
            meta.cancelled = True
            active_uploads.pop(tid, None)
            _enqueue_cleanup(tid, meta.part_path)
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": f"Upload chunk exceeds max payload ({MAX_UPLOAD_CHUNK_BYTES} bytes)",
                }
            )
            return

        if meta.received + len(chunk) > meta.expected_size:
            meta.cancelled = True
            active_uploads.pop(tid, None)
            _enqueue_cleanup(tid, meta.part_path)
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": "Upload size exceeded declared size",
                }
            )
            return

        meta.received += len(chunk)
        q = _ensure_upload_worker()
        q.put_nowait(("chunk", tid, chunk, meta))

    def _handle_upload_end(data: dict[str, Any]) -> None:
        tid = str(data.get("transfer_id") or "")
        meta = active_uploads.get(tid)
        if meta is None or meta.cancelled:
            return

        if not _safe_enabled():
            meta.cancelled = True
            active_uploads.pop(tid, None)
            _enqueue_cleanup(tid, meta.part_path)
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": DISABLED_TRANSFER_MESSAGE,
                }
            )
            return

        if meta.received != meta.expected_size:
            meta.cancelled = True
            active_uploads.pop(tid, None)
            _enqueue_cleanup(tid, meta.part_path)
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "upload",
                    "message": (
                        f"Upload size mismatch (received {meta.received}, "
                        f"expected {meta.expected_size})"
                    ),
                }
            )
            return

        q = _ensure_upload_worker()
        q.put_nowait(("end", tid, meta))

    def _validate_download_sync(raw_path: str) -> tuple[Path, int]:
        src = _validate_sandbox_path(raw_path, resolved_default_dir, resolved_allowed_roots)
        if not src.is_file():
            raise FileNotFoundError(f"File not found: {src}")
        size = int(src.stat().st_size)
        if size > MAX_FILE_TRANSFER_BYTES:
            raise ValueError(f"File size exceeds limit ({MAX_FILE_TRANSFER_BYTES} bytes)")
        return src, size

    async def _run_download(tid: str, raw_path: str) -> None:
        tid_bytes = tid.encode("ascii")
        sent_bytes = 0
        chunk_idx = 0
        try:
            try:
                src, size = await asyncio.to_thread(_validate_download_sync, raw_path)
            except (PermissionError, FileNotFoundError, OSError, ValueError) as exc:
                if _is_open():
                    _send_json(
                        {
                            "type": "transfer_error",
                            "transfer_id": tid,
                            "direction": "download",
                            "message": str(exc),
                        }
                    )
                return

            if not _is_open():
                return
            if not _safe_enabled():
                _send_json(
                    {
                        "type": "transfer_error",
                        "transfer_id": tid,
                        "direction": "download",
                        "message": DISABLED_TRANSFER_MESSAGE,
                    }
                )
                return

            _send_json(
                {
                    "type": "download_start",
                    "transfer_id": tid,
                    "name": src.name,
                    "size": size,
                }
            )
            with open(src, "rb") as fh:
                while _is_open():
                    if not _safe_enabled():
                        _send_json(
                            {
                                "type": "transfer_error",
                                "transfer_id": tid,
                                "direction": "download",
                                "message": DISABLED_TRANSFER_MESSAGE,
                            }
                        )
                        return
                    chunk = await asyncio.to_thread(fh.read, FILE_CHUNK_SIZE)
                    if not chunk:
                        break
                    while (
                        _is_open()
                        and _safe_enabled()
                        and int(getattr(channel, "bufferedAmount", 0) or 0) > BUFFER_HIGH_WATER
                    ):
                        await asyncio.sleep(0.01)
                    if not _is_open():
                        return
                    if not _safe_enabled():
                        _send_json(
                            {
                                "type": "transfer_error",
                                "transfer_id": tid,
                                "direction": "download",
                                "message": DISABLED_TRANSFER_MESSAGE,
                            }
                        )
                        return
                    channel.send(tid_bytes + chunk)
                    sent_bytes += len(chunk)
                    chunk_idx += 1
                    if chunk_idx % 8 == 0:
                        await asyncio.sleep(0)

            if _is_open() and _safe_enabled():
                logger.info("File download completed (%s, %d bytes)", tid, sent_bytes)
                _emit_event(
                    {
                        "direction": "download",
                        "transfer_id": tid,
                        "name": src.name,
                        "path": str(src),
                        "size": sent_bytes,
                    }
                )
                _send_json(
                    {
                        "type": "download_end",
                        "transfer_id": tid,
                        "size": sent_bytes,
                    }
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Download transfer %s failed: %s", tid, exc)
            if _is_open():
                _send_json(
                    {
                        "type": "transfer_error",
                        "transfer_id": tid,
                        "direction": "download",
                        "message": str(exc),
                    }
                )
        finally:
            if downloads.get(tid) is asyncio.current_task():
                downloads.pop(tid, None)

    def _handle_download_request(data: dict[str, Any]) -> None:
        tid = str(data.get("transfer_id") or "")
        if not _safe_enabled():
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "download",
                    "message": DISABLED_FS_MESSAGE,
                }
            )
            return

        if not _TRANSFER_ID_RE.fullmatch(tid) or tid in downloads or tid in active_uploads:
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "download",
                    "message": "Invalid or duplicate transfer_id",
                }
            )
            return

        if len(active_uploads) + len(downloads) >= MAX_CONCURRENT_TRANSFERS:
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "download",
                    "message": f"Too many concurrent transfers (max {MAX_CONCURRENT_TRANSFERS})",
                }
            )
            return

        raw_path = data.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            _send_json(
                {
                    "type": "transfer_error",
                    "transfer_id": tid,
                    "direction": "download",
                    "message": "Invalid download path",
                }
            )
            return

        downloads[tid] = _spawn_task(_run_download(tid, raw_path.strip()))

    def _handle_transfer_cancel(data: dict[str, Any]) -> None:
        tid = str(data.get("transfer_id") or "")
        meta = active_uploads.pop(tid, None)
        if meta is not None:
            meta.cancelled = True
            _enqueue_cleanup(tid, meta.part_path)
            _send_json({"type": "transfer_cancelled", "transfer_id": tid})
            return

        dl_task = downloads.pop(tid, None)
        if dl_task is not None:
            dl_task.cancel()
            _send_json({"type": "transfer_cancelled", "transfer_id": tid})

    if getattr(channel, "readyState", None) == "open":
        _send_status()
    else:
        @channel.on("open")
        def _on_open() -> None:
            _send_status()

    @channel.on("message")
    def _on_message(message: str | bytes | bytearray | memoryview) -> None:
        if closed:
            return
        if isinstance(message, (bytes, bytearray, memoryview)):
            _handle_binary_chunk(message)
            return

        try:
            data = json.loads(message)
        except Exception as exc:
            logger.debug("Ignoring non-JSON files DataChannel message: %s", exc)
            return

        if not isinstance(data, dict):
            return

        msg_type = data.get("type")
        if msg_type == "fs_list":
            raw_path = data.get("path")
            _spawn_task(_handle_fs_list(str(raw_path) if raw_path is not None else None))
        elif msg_type == "upload_start":
            _handle_upload_start(data)
        elif msg_type == "upload_end":
            _handle_upload_end(data)
        elif msg_type == "download_request":
            _handle_download_request(data)
        elif msg_type == "transfer_cancel":
            _handle_transfer_cancel(data)
        elif msg_type == "fs_status_request":
            _send_status()
        else:
            logger.debug("Unhandled files DataChannel message type: %r", msg_type)

    @channel.on("close")
    def _on_close() -> None:
        nonlocal closed, upload_worker_task
        if closed:
            return
        closed = True

        for dl_task in list(downloads.values()):
            dl_task.cancel()
        downloads.clear()
        for task in list(bg_tasks):
            task.cancel()
        bg_tasks.clear()

        if upload_worker_task is not None and not upload_worker_task.done():
            upload_worker_task.cancel()
        upload_worker_task = None

        known_paths: list[Path] = []
        for meta in active_uploads.values():
            meta.cancelled = True
            if meta.part_path is not None:
                known_paths.append(meta.part_path)
        active_uploads.clear()

        try:
            cleanup_fut = io_executor.submit(_io_cleanup_all, known_paths)
            cleanup_fut.add_done_callback(lambda _f: _shutdown_executor_soon())
        except RuntimeError:
            _shutdown_executor_soon()

    return FileChannelController(_notify_enabled_changed)
