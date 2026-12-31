"""Confined file access for the MCP tools.

Tool arguments come from a language model, so any of them may be hostile, and other
processes in the sandbox may change the workspace while a call runs. Three rules
keep a call inside the workspace:

- The root is opened once, and every path is walked from that descriptor one
  component at a time, with `O_NOFOLLOW`. Symbolic links are read and expanded here,
  never by the kernel, so a link swapped in during the walk makes the open fail.
- Checks on a file are made on the open descriptor, not on its name.
- Writes go to a new file that is renamed over the target. The old inode is never
  written to, so a hard link made during the call cannot carry a write outside.

A descriptor follows its directory: when another process moves a directory out of the
workspace during a call, a write may still land in it. No system call can rule that
out, but a workspace that is its own mount does, because renames cannot leave it.

Errors are raised as `ToolError` and never contain a path.
"""

import contextlib
import errno
import fcntl
import os
import secrets
import stat
import threading
import time
from collections.abc import Iterator
from typing import NamedTuple

from fastmcp.exceptions import ToolError

ROOT_VARIABLE = "TOOLKIT_WORKSPACE_ROOT"
DEFAULT_ROOT = "/workspace"

MAX_BYTES = 1024 * 1024  # of a file, before and after a call, and of each text argument
MAX_PATH = 4096  # characters
MAX_DEPTH = 64  # directories below the root; each holds a descriptor during a call
MAX_LINKS = 40  # symbolic links followed in one path, as in Linux
LOCK_SECONDS = 10.0  # to wait for another process that is changing the same directory

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# For the directories above the root, which may be searchable but not readable. Linux
# has O_PATH for this and macOS has O_SEARCH.
_SEARCH = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))
_ANCESTOR = _SEARCH | os.O_DIRECTORY | os.O_NOFOLLOW
# O_NONBLOCK keeps the open from waiting when a FIFO is swapped in.
_FILE = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC


class _Workspace(NamedTuple):
    fd: int
    path: str  # resolved; only used to recognise absolute links back into the root


# One call at a time in this process: the descriptors and memory in use are those of a
# single call. `_exclusive` keeps the changes of other server processes apart.
_lock = threading.Lock()
_workspace: _Workspace | None = None


def open_workspace() -> _Workspace:
    """Return the workspace, checking and opening its root on first use."""
    global _workspace
    if _workspace is None:
        configured = os.environ.get(ROOT_VARIABLE, DEFAULT_ROOT)
        if not configured.startswith("/"):
            raise ToolError(f"{ROOT_VARIABLE} must be an absolute path")
        path = os.path.realpath(configured)
        try:
            fd = _open_root(path)
            # Compared by identity, because "//" and bind mounts are also "/".
            try:
                is_root = os.path.samestat(os.fstat(fd), os.stat("/"))
            except BaseException:
                os.close(fd)
                raise
        except OSError as error:
            reason = os.strerror(error.errno) if error.errno else "input/output error"
            raise ToolError(f"{ROOT_VARIABLE} cannot be opened: {reason}") from None
        if is_root:
            os.close(fd)
            raise ToolError(f"{ROOT_VARIABLE} must not be the filesystem root")
        _workspace = _Workspace(fd, path)
    return _workspace


def _open_root(path: str) -> int:
    """Open a resolved path from "/" down, refusing a link swapped in at any level."""
    parts = [part for part in path.split("/") if part]
    fd = os.open("/", _ANCESTOR if parts else _DIRECTORY)
    for position, part in enumerate(parts, start=1):
        flags = _DIRECTORY if position == len(parts) else _ANCESTOR
        try:
            child = os.open(part, flags, dir_fd=fd)
        finally:
            os.close(fd)
        fd = child
    return fd


def close_workspace() -> None:
    """Forget the root, so that the next use reads the environment again."""
    global _workspace
    if _workspace is not None:
        os.close(_workspace.fd)
        _workspace = None


def read(path: str) -> str:
    """Return the text of a file."""
    with _call(), _parent(path) as (directory, name):
        data, _ = _read(directory, name, os.O_RDONLY)
        return _decode(data)


def write(path: str, content: str) -> int:
    """Create or replace a file and return its size in bytes."""
    data = _encode(content, "content")
    with _change(path) as (directory, name):
        try:
            # For writing, although only its status is used: the rename below would
            # replace a read-only file as well.
            fd = _open_file(directory, name, os.O_WRONLY)
        except FileNotFoundError:
            existing = None
        else:
            try:
                existing = os.fstat(fd)
            finally:
                os.close(fd)
            _refuse_hard_link(existing)
        _replace(directory, name, data, existing)
    return len(data)


def edit(path: str, old_string: str, new_string: str) -> int:
    """Replace the only occurrence of a string and return the new size in bytes."""
    old = _encode(old_string, "old_string")
    new = _encode(new_string, "new_string")
    if not old:
        raise ToolError("old_string must not be empty")
    with _change(path) as (directory, name):
        data, existing = _read(directory, name, os.O_RDWR)
        _refuse_hard_link(existing)
        _decode(data)  # only to refuse what `read` refuses
        start = data.find(old)
        if start < 0:
            raise ToolError("old_string was not found in the file")
        # From the next byte, so that overlapping matches count as well.
        if data.find(old, start + 1) >= 0:
            raise ToolError("old_string occurs more than once in the file")
        if len(data) - len(old) + len(new) > MAX_BYTES:
            raise _too_large("the edited file")
        data = data[:start] + new + data[start + len(old) :]
        _replace(directory, name, data, existing, require_unchanged=True)
    return len(data)


@contextlib.contextmanager
def _call() -> Iterator[None]:
    """Run one call at a time and drop the paths that system errors carry."""
    with _lock:
        try:
            yield
        except OSError as error:
            reason = os.strerror(error.errno) if error.errno else "input/output error"
            raise ToolError(f"The file operation failed: {reason}") from None


@contextlib.contextmanager
def _parent(path: str) -> Iterator[tuple[int, str]]:
    """Yield a descriptor of the directory that holds `path`, and the final name.

    The name was not a symbolic link when it was looked at. It may be one by now, so
    callers open it with `O_NOFOLLOW`.
    """
    if len(path) > MAX_PATH:
        raise ToolError("path is too long")
    if "\0" in path:
        raise ToolError("path must not contain NUL bytes")
    if path.startswith("/"):
        raise ToolError("path must be relative to the workspace")
    parts = path.split("/")
    if ".." in parts:
        raise ToolError("path must not contain '..'")
    if parts[-1] in ("", "."):
        raise ToolError("path must name a file")
    try:
        os.fsencode(path)
    except UnicodeEncodeError:
        raise ToolError("path is not valid Unicode text") from None

    root = open_workspace()
    opened: list[int] = []  # the directories walked into, below the root
    try:
        yield _walk(root, opened, parts)
    finally:
        for fd in opened:
            os.close(fd)


@contextlib.contextmanager
def _change(path: str) -> Iterator[tuple[int, str]]:
    """Like `_call` and `_parent`, with the directory locked by `_exclusive`.

    While another process has the directory, this waits outside `_call` and with no
    descriptor of its own, so that other calls can run. Each attempt walks the path
    again.
    """
    deadline: float | None = None
    while True:
        with _call():
            if deadline is not None and time.monotonic() >= deadline:
                raise _busy()
            with _parent(path) as (directory, name), _exclusive(directory) as locked:
                if locked:
                    yield directory, name
                    return
        now = time.monotonic()
        if deadline is None:
            deadline = now + LOCK_SECONDS
        remaining = deadline - now
        if remaining <= 0:
            raise _busy()
        time.sleep(min(0.01, remaining))
        if time.monotonic() >= deadline:
            raise _busy()


@contextlib.contextmanager
def _exclusive(directory: int) -> Iterator[bool]:
    """Keep other server processes from changing files in a directory.

    Yields whether the lock was free; it never waits. The lock is on the directory
    itself: a file's own inode is replaced by every change, and a lock file would show
    up in the workspace. The kernel drops the lock with the descriptor, also when the
    process is killed.
    """
    # Opened again, because the root's descriptor stays open between calls.
    fd = os.open(".", _DIRECTORY, dir_fd=directory)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            locked = False
        else:
            locked = True
        yield locked
    finally:
        os.close(fd)


def _walk(root: _Workspace, opened: list[int], parts: list[str]) -> tuple[int, str]:
    pending = parts[::-1]
    links = 0
    while pending:
        part = pending.pop()
        directory = opened[-1] if opened else root.fd
        if part in ("", "."):
            continue
        if part == "..":  # only from a link
            if not opened:
                raise _outside()
            os.close(opened.pop())
            continue
        target = _read_link(directory, part)
        if target is not None:
            links += 1
            if links > MAX_LINKS:
                raise ToolError("path has too many symbolic links")
            if target.startswith("/"):
                if target != root.path and not target.startswith(root.path + "/"):
                    raise _outside()
                target = target[len(root.path) :]
                while opened:
                    os.close(opened.pop())
            pending.extend(reversed(target.split("/")))
            continue
        if not pending:
            return directory, part
        if len(opened) >= MAX_DEPTH:
            raise ToolError("path is too deep")
        opened.append(os.open(part, _DIRECTORY, dir_fd=directory))
    # A link whose target ends in "/", "." or "..".
    raise _not_regular()


def _read_link(directory: int, name: str) -> str | None:
    """Return the target of a symbolic link, or None for anything else."""
    try:
        return os.readlink(name, dir_fd=directory)
    except OSError as error:
        if error.errno in (errno.EINVAL, errno.ENOENT):
            return None
        raise


def _open_file(directory: int, name: str, access: int) -> int:
    """Open an existing regular file."""
    # Looked at first because opening a device or a FIFO can have side effects. The
    # check that counts is the one on the descriptor.
    status = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(status.st_mode):
        raise _not_regular()
    fd = os.open(name, access | _FILE, dir_fd=directory)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _not_regular()
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read(directory: int, name: str, access: int) -> tuple[bytes, os.stat_result]:
    fd = _open_file(directory, name, access)
    with open(fd, "rb", buffering=0) as file:
        status = os.fstat(fd)
        # Bounded by what is read, not by st_size, because the file may be growing.
        data = bytearray()
        while len(data) <= MAX_BYTES:
            chunk = file.read(MAX_BYTES + 1 - len(data))
            if not chunk:
                return bytes(data), status
            data += chunk
    raise _too_large("the file")


def _replace(
    directory: int,
    name: str,
    data: bytes,
    existing: os.stat_result | None,
    *,
    require_unchanged: bool = False,
) -> None:
    """Put a new file with `data` in place of `name`, keeping the permission bits.

    With `require_unchanged`, refuse when `name` is no longer the file that
    `existing` describes.
    """
    temporary = f".toolkit-{secrets.token_hex(16)}.tmp"
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE,
        0o644 if existing is None else 0o600,
        dir_fd=directory,
    )
    try:
        with open(fd, "wb") as file:
            file.write(data)
            if existing is not None:
                os.fchmod(fd, existing.st_mode & 0o777)
        if require_unchanged and existing is not None:
            current = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if _version(current) != _version(existing):
                raise ToolError("the file changed during the edit; read it again")
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        # The first error is the one to report, also when this fails.
        with contextlib.suppress(OSError):
            os.unlink(temporary, dir_fd=directory)
        raise


def _version(status: os.stat_result) -> tuple[int, int, int, int]:
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns


def _refuse_hard_link(status: os.stat_result) -> None:
    if status.st_nlink > 1:
        raise ToolError("the file has more than one hard link and cannot be changed")


def _encode(text: str, argument: str) -> bytes:
    # The first test avoids encoding a huge argument only to refuse it.
    if len(text) > MAX_BYTES:
        raise _too_large(argument)
    try:
        data = text.encode()
    except UnicodeEncodeError:
        raise ToolError(f"{argument} is not valid Unicode text") from None
    if len(data) > MAX_BYTES:
        raise _too_large(argument)
    return data


def _decode(data: bytes) -> str:
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise ToolError("the file is not UTF-8 text") from None


def _too_large(what: str) -> ToolError:
    return ToolError(f"{what} is too large: the limit is {MAX_BYTES} bytes")


def _outside() -> ToolError:
    return ToolError("path leads outside the workspace")


def _not_regular() -> ToolError:
    return ToolError("path is not a regular file")


def _busy() -> ToolError:
    # Any process that can read the directory can hold the lock.
    return ToolError("the directory is busy: another process has locked it; try again")
