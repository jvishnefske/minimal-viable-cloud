"""Event-driven wait helpers (log watchers, inotify file watchers, process streams, systemd notify).

Replaces fixed time.sleep() delays and polling loops with deadline-bounded reactive waits.
All helpers accept an injectable ``clock`` and work with fake in-memory streams so unit tests
run instantaneously with zero real sleeping.
"""

from __future__ import annotations

import collections
import ctypes
import errno
import io
import os
import re
import selectors
import socket
import struct
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import IO, Any, TypeVar

T = TypeVar("T")

_IN_MODIFY = 0x00000002
_IN_ATTRIB = 0x00000004
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_NONBLOCK = 0o4000
_IN_CLOEXEC = 0o2000000
_INOTIFY_EVENT_HEADER = struct.Struct("iIII")


def _load_libc() -> ctypes.CDLL:
    return ctypes.CDLL("libc.so.6", use_errno=True)


def sd_notify(state: str, *, env: dict[str, str] | None = None) -> bool:
    """Send a systemd readiness notification (e.g. ``READY=1``) over ``NOTIFY_SOCKET``.

    Returns True when a notification socket was configured and the datagram was sent.
    """
    source = os.environ if env is None else env
    addr = source.get("NOTIFY_SOCKET")
    if not addr:
        return False
    sock_addr = "\0" + addr[1:] if addr.startswith("@") else addr
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(state.encode("utf-8"), sock_addr)
    return True


def _stream_fileno(stream: Any) -> int | None:
    """Return an OS file descriptor for ``stream`` if selectable, else None."""
    fn = getattr(stream, "fileno", None)
    if not callable(fn):
        return None
    try:
        fd = fn()
    except (OSError, io.UnsupportedOperation, ValueError):
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


def _compile_pattern(pattern: str | re.Pattern[str]) -> re.Pattern[str]:
    return re.compile(pattern) if isinstance(pattern, str) else pattern


def _read_lines_selectable(
    fd: int,
    deadline: float,
    clock: Callable[[], float],
) -> Iterable[str]:
    """Yield decoded lines from a selectable file descriptor until EOF or ``deadline``."""
    sel = selectors.DefaultSelector()
    sel.register(fd, selectors.EVENT_READ)
    buf = b""
    try:
        while True:
            while b"\n" in buf:
                raw_line, buf = buf.split(b"\n", 1)
                yield raw_line.decode("utf-8", errors="replace")
            remaining = deadline - clock()
            if remaining <= 0:
                if buf:
                    yield buf.decode("utf-8", errors="replace")
                return
            ready = sel.select(timeout=remaining)
            if not ready:
                if buf:
                    yield buf.decode("utf-8", errors="replace")
                return
            chunk = os.read(fd, 4096)
            if not chunk:
                if buf:
                    yield buf.decode("utf-8", errors="replace")
                return
            buf += chunk
    finally:
        sel.close()


def _iter_stream_lines(
    stream: IO[str] | IO[bytes] | Iterable[str] | Iterable[bytes],
    deadline: float,
    clock: Callable[[], float],
) -> Iterable[str]:
    """Yield text lines from either a selectable OS stream or an in-memory iterable."""
    fd = _stream_fileno(stream)
    if fd is not None:
        yield from _read_lines_selectable(fd, deadline, clock)
        return
    for raw in stream:
        if clock() >= deadline:
            return
        if isinstance(raw, bytes):
            yield raw.decode("utf-8", errors="replace").rstrip("\r\n")
        else:
            yield raw.rstrip("\r\n")


def wait_for_stream_condition(
    stream: IO[str] | IO[bytes] | Iterable[str] | Iterable[bytes],
    predicate: Callable[[str], T | None],
    timeout_s: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    description: str = "stream condition",
    on_line: Callable[[str], None] | None = None,
) -> T:
    """Block on ``stream`` until ``predicate(line)`` returns a non-None value or ``timeout_s`` expires."""
    deadline = clock() + timeout_s
    tail: collections.deque[str] = collections.deque(maxlen=10)
    for line in _iter_stream_lines(stream, deadline, clock):
        tail.append(line)
        if on_line is not None:
            on_line(line)
        result = predicate(line)
        if result is not None:
            return result
        if clock() >= deadline:
            break
    recent = "\n".join(tail)
    raise TimeoutError(f"Timed out waiting for {description} within {timeout_s}s; recent output:\n{recent}")


def wait_for_log(
    stream: IO[str] | IO[bytes] | Iterable[str] | Iterable[bytes],
    pattern: str | re.Pattern[str],
    timeout_s: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    on_line: Callable[[str], None] | None = None,
) -> re.Match[str]:
    """Block on ``stream`` and return the regex match the moment a line matches ``pattern``."""
    compiled = _compile_pattern(pattern)
    return wait_for_stream_condition(
        stream,
        compiled.search,
        timeout_s,
        clock=clock,
        description=f"log pattern {compiled.pattern!r}",
        on_line=on_line,
    )


def _terminate_child(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def wait_for_process_condition(
    cmd: Sequence[str],
    predicate: Callable[[str], T | None],
    timeout_s: float,
    *,
    env: dict[str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    description: str = "process stream condition",
    on_line: Callable[[str], None] | None = None,
) -> T:
    """Spawn a streaming command (e.g. ``kubectl --watch`` or ``journalctl -f``) and wait reactively."""
    proc = subprocess.Popen(
        list(cmd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        assert proc.stdout is not None
        return wait_for_stream_condition(
            proc.stdout,
            predicate,
            timeout_s,
            clock=clock,
            description=description,
            on_line=on_line,
        )
    finally:
        _terminate_child(proc)
        if proc.stdout is not None:
            proc.stdout.close()


def wait_for_process_log(
    cmd: Sequence[str],
    pattern: str | re.Pattern[str],
    timeout_s: float,
    *,
    env: dict[str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    on_line: Callable[[str], None] | None = None,
) -> re.Match[str]:
    """Spawn a streaming command and return as soon as a line matches ``pattern``."""
    compiled = _compile_pattern(pattern)
    return wait_for_process_condition(
        cmd,
        compiled.search,
        timeout_s,
        env=env,
        clock=clock,
        description=f"pattern {compiled.pattern!r} from {cmd[0]}",
        on_line=on_line,
    )


def drain_stream_async(stream: IO[bytes] | IO[str] | None) -> threading.Thread | None:
    """Drain remaining output of a long-lived child stream on a daemon thread to prevent pipe deadlock."""
    if stream is None:
        return None

    def _drain() -> None:
        try:
            while stream.read(4096):
                pass
        except (OSError, ValueError):
            pass

    thread = threading.Thread(target=_drain, daemon=True)
    thread.start()
    return thread


def wait_until(
    check: Callable[[], T | None],
    wait_next: Callable[[float], None] | None,
    timeout_s: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    description: str = "condition",
) -> T:
    """Evaluate ``check()`` and block on ``wait_next(remaining)`` until truthy or ``timeout_s`` expires.

    ``wait_next`` must block on an event source (stream line, Condition, selector, etc.) rather
    than sleeping. When ``wait_next`` is None, ``check()`` is re-evaluated until it returns a
    non-None result or the deadline expires (useful for unit tests with fake clocks/mocks).
    """
    deadline = clock() + timeout_s
    while True:
        result = check()
        if result is not None:
            return result
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for {description} within {timeout_s}s")
        if wait_next is not None:
            wait_next(remaining)


def wait_with_process_stream(
    cmd: Sequence[str],
    check: Callable[[], T | None],
    timeout_s: float,
    *,
    env: dict[str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    description: str = "condition",
) -> T:
    """Evaluate ``check()`` immediately, then re-check on every line emitted by ``cmd`` until ready."""
    deadline = clock() + timeout_s
    result = check()
    if result is not None:
        return result
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError(f"Timed out waiting for {description} within {timeout_s}s")

    proc = subprocess.Popen(
        list(cmd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        assert proc.stdout is not None
        # Re-check once after subscribing to close the race window before the stream attached.
        result = check()
        if result is not None:
            return result
        for _line in _iter_stream_lines(proc.stdout, deadline, clock):
            result = check()
            if result is not None:
                return result
            if clock() >= deadline:
                break
        # Final check before failing on EOF/deadline.
        result = check()
        if result is not None:
            return result
    finally:
        _terminate_child(proc)
        if proc.stdout is not None:
            proc.stdout.close()
    raise TimeoutError(f"Timed out waiting for {description} within {timeout_s}s")


class _InotifyWatcher:
    """Minimal Linux inotify wrapper using libc via ctypes + selectors (zero polling, zero deps)."""

    def __init__(self) -> None:
        self._libc = _load_libc()
        fd = int(self._libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC))
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        self.fd = fd
        self._sel = selectors.DefaultSelector()
        self._sel.register(self.fd, selectors.EVENT_READ)

    def add_watch(self, path: Path, mask: int) -> int:
        wd = int(self._libc.inotify_add_watch(self.fd, os.fsencode(str(path)), mask))
        if wd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        return wd

    def wait_event(self, timeout_s: float) -> bool:
        if timeout_s <= 0:
            return False
        ready = self._sel.select(timeout=timeout_s)
        if not ready:
            return False
        try:
            data = os.read(self.fd, 4096)
        except BlockingIOError:
            return False
        except OSError as exc:
            if exc.errno == errno.EAGAIN:
                return False
            raise
        # Verify at least one full inotify_event struct was read.
        return len(data) >= _INOTIFY_EVENT_HEADER.size

    def close(self) -> None:
        self._sel.close()
        os.close(self.fd)

    def __enter__(self) -> _InotifyWatcher:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def wait_for_file_log(
    path: Path,
    pattern: str | re.Pattern[str],
    timeout_s: float,
    *,
    start_offset: int = 0,
    clock: Callable[[], float] = time.monotonic,
    abort_check: Callable[[], None] | None = None,
) -> re.Match[str]:
    """Watch a growing log file via Linux inotify and return as soon as a line matches ``pattern``.

    Reads existing content starting at ``start_offset`` first, then blocks on inotify events
    for file creation (in ``path.parent``) and modifications (on ``path``) with zero sleeping.
    """
    compiled = _compile_pattern(pattern)
    deadline = clock() + timeout_s
    offset = max(0, start_offset)
    carry = ""
    tail: collections.deque[str] = collections.deque(maxlen=10)

    def scan_new_bytes() -> re.Match[str] | None:
        nonlocal offset, carry
        if not path.exists():
            return None
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size < offset:
                offset = 0
                carry = ""
            f.seek(offset)
            chunk = f.read()
            offset = f.tell()
        if not chunk:
            return None
        text = carry + chunk.decode("utf-8", errors="replace")
        lines = text.splitlines(keepends=True)
        carry = ""
        for raw_line in lines:
            if not raw_line.endswith(("\n", "\r")):
                carry = raw_line
                # Also match prompts written without a trailing newline (e.g. `pve-node login: `).
                m = compiled.search(raw_line)
                if m is not None:
                    return m
                continue
            clean = raw_line.rstrip("\r\n")
            tail.append(clean)
            m = compiled.search(clean)
            if m is not None:
                return m
        return None

    with _InotifyWatcher() as watcher:
        path.parent.mkdir(parents=True, exist_ok=True)
        watcher.add_watch(path.parent, _IN_CREATE | _IN_MOVED_TO | _IN_MODIFY)
        file_watched = False

        while True:
            if abort_check is not None:
                abort_check()
            if path.exists() and not file_watched:
                watcher.add_watch(path, _IN_MODIFY | _IN_ATTRIB | _IN_CLOSE_WRITE)
                file_watched = True
            match = scan_new_bytes()
            if match is not None:
                return match
            remaining = deadline - clock()
            if remaining <= 0:
                break
            watcher.wait_event(remaining)

    recent = "\n".join(tail)
    raise TimeoutError(
        f"Timed out waiting for pattern {compiled.pattern!r} in {path} within {timeout_s}s; recent lines:\n{recent}"
    )
