"""Durable atomic writes for small application state files on Windows and POSIX."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve()).casefold()
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.RLock())


@contextmanager
def _process_lock(path: Path, timeout: float = 30.0) -> Iterator[None]:
    """Coordinate independent app/worker processes updating the same JSON file."""
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            deadline = time.monotonic() + timeout
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timeout menunggu lock file {lock_path}")
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timeout menunggu lock file {lock_path}")
                    time.sleep(0.05)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def atomic_write_bytes(path: str | Path, content: bytes, *, replace_retries: int = 24) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    local_lock = _thread_lock_for(target)
    with local_lock, _process_lock(target):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())

            # Antivirus/indexer/Explorer may briefly hold the destination on Windows.
            # Clear only the read-only attribute, then retry transient sharing errors.
            if target.exists():
                try:
                    current = target.stat().st_mode
                    if not (current & stat.S_IWRITE):
                        os.chmod(target, current | stat.S_IWRITE)
                except OSError:
                    pass
            delay = 0.15
            last_error: OSError | None = None
            for attempt in range(max(1, int(replace_retries))):
                try:
                    os.replace(str(tmp), str(target))
                    last_error = None
                    break
                except OSError as exc:
                    last_error = exc
                    winerror = getattr(exc, "winerror", None)
                    transient = isinstance(exc, PermissionError) or winerror in {5, 32, 33}
                    if not transient or attempt >= replace_retries - 1:
                        break
                    time.sleep(delay)
                    delay = min(1.5, delay * 1.6)
            if last_error is not None:
                raise OSError(
                    getattr(last_error, "errno", None),
                    f"Gagal mengganti {target.name} setelah {replace_retries} percobaan. "
                    "File mungkin sedang dikunci proses lain/antivirus atau folder tidak memiliki izin tulis. "
                    f"Detail Windows: {last_error}", str(target),
                ) from last_error
            if os.name != "nt":
                try:
                    directory_fd = os.open(str(target.parent), os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    pass
            return target
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_json(path: str | Path, value: Any, *, indent: int = 2) -> Path:
    payload = json.dumps(value, ensure_ascii=False, indent=indent, default=str).encode("utf-8")
    return atomic_write_bytes(path, payload)
