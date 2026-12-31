import asyncio
import errno
import fcntl
import importlib.util
import os
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from toolkit_core.mcp import workspace as workspace_module
from toolkit_core.mcp.server import mcp
from toolkit_core.mcp.workspace import (
    MAX_BYTES,
    MAX_DEPTH,
    MAX_LINKS,
    MAX_PATH,
    close_workspace,
)

SECRET = "outside secret"

# One valid set of arguments per tool, apart from the path.
CALLS = [
    ("read_file", {}),
    ("write_file", {"content": "new"}),
    ("edit_file", {"old_string": "outside", "new_string": "new"}),
]
WRITES = CALLS[1:]


@pytest.fixture
def outside(workspace: Path) -> Path:
    """A directory next to the workspace, holding a file no tool may reach."""
    directory = workspace.parent / "outside"
    directory.mkdir()
    (directory / "secret.txt").write_text(SECRET)
    return directory


async def call(tool: str, **arguments: str) -> str:
    async with Client(mcp) as client:
        return (await client.call_tool(tool, arguments)).data


async def refused(tool: str, workspace: Path, match: str, **arguments: str) -> None:
    """The call fails with the expected reason and names no absolute path."""
    with pytest.raises(ToolError, match=match) as caught:
        await call(tool, **arguments)
    message = str(caught.value)
    assert "/" not in message
    assert workspace.parent.name not in message


def assert_untouched(outside: Path) -> None:
    assert [entry.name for entry in outside.iterdir()] == ["secret.txt"]
    assert (outside / "secret.txt").read_text() == SECRET


async def test_read_returns_the_exact_text(workspace: Path) -> None:
    (workspace / "sub").mkdir()
    (workspace / "sub" / "a.txt").write_bytes("caf\u00e9\r\nend".encode())
    assert await call("read_file", path="sub/a.txt") == "caf\u00e9\r\nend"


async def test_read_refuses_non_utf8(workspace: Path) -> None:
    (workspace / "a.bin").write_bytes(b"\xff\xfe")
    await refused("read_file", workspace, "UTF-8", path="a.bin")


async def test_write_creates_and_replaces(workspace: Path) -> None:
    target = workspace / "a.txt"
    reply = await call("write_file", path="a.txt", content="\u00e9\r\n")
    assert reply == "Wrote 4 bytes."
    assert target.read_bytes() == "\u00e9\r\n".encode()
    target.chmod(0o750)
    await call("write_file", path="a.txt", content="two")
    assert target.read_text() == "two"
    assert stat.S_IMODE(target.stat().st_mode) == 0o750
    assert [entry.name for entry in workspace.iterdir()] == ["a.txt"]


async def test_write_needs_an_existing_parent(workspace: Path) -> None:
    await refused("write_file", workspace, "No such file", path="no/a.txt", content="")
    assert list(workspace.iterdir()) == []


async def test_edit_replaces_the_only_match(workspace: Path) -> None:
    target = workspace / "a.txt"
    target.write_bytes(b"one\r\ntwo\r\n")
    target.chmod(0o750)
    reply = await call("edit_file", path="a.txt", old_string="two", new_string="2")
    assert reply == "Edited the file; it now has 8 bytes."
    assert target.read_bytes() == b"one\r\n2\r\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o750


async def test_edit_refuses_non_utf8(workspace: Path) -> None:
    target = workspace / "a.bin"
    target.write_bytes(b"one\xff\xfe")
    before = target.stat()
    await refused(
        "edit_file", workspace, "UTF-8", path="a.bin", old_string="one", new_string="1"
    )
    assert target.read_bytes() == b"one\xff\xfe"
    assert target.stat().st_ino == before.st_ino
    assert [entry.name for entry in workspace.iterdir()] == ["a.bin"]


async def test_new_files_are_not_writable_by_others(workspace: Path) -> None:
    umask = os.umask(0)
    try:
        await call("write_file", path="a.txt", content="")
    finally:
        os.umask(umask)
    assert stat.S_IMODE((workspace / "a.txt").stat().st_mode) == 0o644


async def test_concurrent_edits_are_all_kept(workspace: Path) -> None:
    words = [f"<{number}>" for number in range(20)]
    (workspace / "a.txt").write_text("".join(words))
    async with Client(mcp) as client:
        await asyncio.gather(
            *(
                client.call_tool(
                    "edit_file",
                    {"path": "a.txt", "old_string": word, "new_string": "x"},
                )
                for word in words
            )
        )
    assert (workspace / "a.txt").read_text() == "x" * len(words)


# Edits a file in a server process of its own, and stops right before the rename until
# it is told to go on.
PAUSED_EDIT = """
import os
from toolkit_core.mcp import workspace

replace = os.replace

def paused_replace(*args, **kwargs):
    print("paused", flush=True)
    input()
    replace(*args, **kwargs)

os.replace = paused_replace
workspace.edit("sub/a.txt", "one", "1")
"""

# Changes the same file through a workspace that starts at its directory.
SECOND_CALL = """
import sys
from toolkit_core.mcp import workspace

print("started", flush=True)
getattr(workspace, sys.argv[1])("a.txt", *sys.argv[2:])
"""


def start_process(root: Path, code: str, *arguments: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", code, *arguments],
        env={**os.environ, "TOOLKIT_WORKSPACE_ROOT": str(root)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [(("edit", "two", "2"), "1 2"), (("write", "new"), "new")],
)
def test_processes_do_not_lose_each_others_changes(
    workspace: Path, arguments: tuple[str, ...], expected: str
) -> None:
    sub = workspace / "sub"
    sub.mkdir()
    (sub / "a.txt").write_text("one two")
    with start_process(workspace, PAUSED_EDIT) as first:
        try:
            assert first.stdout is not None
            assert first.stdout.readline() == "paused\n"
            with start_process(sub, SECOND_CALL, *arguments) as second:
                try:
                    assert second.stdout is not None
                    assert second.stdout.readline() == "started\n"
                    # Time to finish, which it must not do before the first one has.
                    with pytest.raises(subprocess.TimeoutExpired):
                        second.wait(timeout=1)
                    _, errors = first.communicate("\n", timeout=30)
                    assert first.returncode == 0, errors
                    _, errors = second.communicate(timeout=30)
                    assert second.returncode == 0, errors
                finally:
                    second.kill()
        finally:
            first.kill()
    assert (sub / "a.txt").read_text() == expected
    assert [entry.name for entry in sub.iterdir()] == ["a.txt"]


async def test_killed_process_releases_the_directory_lock(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workspace_module, "LOCK_SECONDS", 0.5)
    sub = workspace / "sub"
    sub.mkdir()
    target = sub / "a.txt"
    target.write_text("one two")
    with start_process(workspace, PAUSED_EDIT) as first:
        try:
            assert first.stdout is not None
            assert first.stdout.readline() == "paused\n"
            fd = os.open(sub, os.O_RDONLY)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            first.kill()
            first.wait(timeout=30)
        finally:
            first.kill()
    await call("edit_file", path="sub/a.txt", old_string="two", new_string="2")
    assert target.read_text() == "one 2"


@pytest.mark.parametrize(("tool", "arguments"), WRITES)
async def test_writes_do_not_wait_forever_for_another_process(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
) -> None:
    monkeypatch.setattr(workspace_module, "LOCK_SECONDS", 0.05)
    target = workspace / "a.txt"
    target.write_text("outside")
    fd = os.open(workspace, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        await refused(tool, workspace, "busy", path="a.txt", **arguments)
        assert await call("read_file", path="a.txt") == "outside"
    finally:
        os.close(fd)
    await call(tool, path="a.txt", **arguments)
    assert target.read_text() == "new"
    assert [entry.name for entry in workspace.iterdir()] == ["a.txt"]


@pytest.mark.parametrize(("tool", "arguments"), WRITES)
def test_waiting_for_another_process_does_not_hold_up_other_directories(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
) -> None:
    function = getattr(workspace_module, tool.removesuffix("_file"))
    for name in ["busy", "free"]:
        (workspace / name).mkdir()
        (workspace / name / "a.txt").write_text("outside")
    real_flock = fcntl.flock
    refusals = threading.Event()

    def flock(fd: int, operation: int) -> None:
        try:
            real_flock(fd, operation)
        except BlockingIOError:
            refusals.set()
            raise

    fd = os.open(workspace / "busy", os.O_RDONLY)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            real_flock(fd, fcntl.LOCK_EX)
            monkeypatch.setattr(fcntl, "flock", flock)
            waiting = pool.submit(function, "busy/a.txt", **arguments)
            assert refusals.wait(timeout=5)
            assert workspace_module.read("free/a.txt") == "outside"
            function("free/a.txt", **arguments)
            assert not waiting.done()
            assert (workspace / "busy" / "a.txt").read_text() == "outside"
        finally:
            os.close(fd)
        waiting.result(timeout=30)
    for name in ["busy", "free"]:
        assert (workspace / name / "a.txt").read_text() == "new"


def test_multiple_threads_and_another_process_share_the_directory_lock(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub = workspace / "sub"
    sub.mkdir()
    (sub / "a.txt").write_text("one <0><1><2><3>")
    free = workspace / "free"
    free.mkdir()
    (free / "a.txt").write_text("outside")

    real_flock = fcntl.flock
    blocked_threads: set[int] = set()
    all_blocked = threading.Event()
    guard = threading.Lock()

    def flock(fd: int, operation: int) -> None:
        try:
            real_flock(fd, operation)
        except BlockingIOError:
            with guard:
                blocked_threads.add(threading.get_ident())
                if len(blocked_threads) == 4:
                    all_blocked.set()
            raise

    with ThreadPoolExecutor(max_workers=4) as pool:
        with start_process(workspace, PAUSED_EDIT) as first:
            try:
                assert first.stdout is not None
                assert first.stdout.readline() == "paused\n"
                monkeypatch.setattr(fcntl, "flock", flock)
                futures = [
                    pool.submit(workspace_module.edit, "sub/a.txt", f"<{i}>", f"[{i}]")
                    for i in range(4)
                ]
                assert all_blocked.wait(timeout=5)
                # Other directories remain accessible while all 4 threads wait on `sub`.
                workspace_module.write("free/a.txt", "updated")
                assert not any(future.done() for future in futures)
                _, stderr = first.communicate("\n", timeout=30)
                assert first.returncode == 0, stderr
            finally:
                first.kill()
        for future in futures:
            future.result(timeout=30)
    assert (sub / "a.txt").read_text() == "1 [0][1][2][3]"
    assert (free / "a.txt").read_text() == "updated"
    assert [entry.name for entry in sub.iterdir()] == ["a.txt"]


@pytest.mark.parametrize(("tool", "arguments"), WRITES)
def test_no_new_attempt_after_the_deadline(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
) -> None:
    """Free the directory while the call sleeps past its deadline."""
    function = getattr(workspace_module, tool.removesuffix("_file"))
    monkeypatch.setattr(workspace_module, "LOCK_SECONDS", 0.5)
    (workspace / "sub").mkdir()
    target = workspace / "sub" / "a.txt"
    target.write_text("outside")
    workspace_module.open_workspace()
    fd = os.open(target.parent, os.O_RDONLY)
    before = len(os.listdir("/dev/fd"))
    real_sleep = time.sleep
    descriptors = []

    def sleep(_seconds: float) -> None:
        descriptors.append(len(os.listdir("/dev/fd")))
        fcntl.flock(fd, fcntl.LOCK_UN)
        real_sleep(0.6)

    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        monkeypatch.setattr(time, "sleep", sleep)
        with pytest.raises(ToolError, match="busy"):
            function("sub/a.txt", **arguments)
    finally:
        os.close(fd)
    assert descriptors == [before]  # a waiting call holds none of its own
    assert target.read_text() == "outside"


@pytest.mark.parametrize(("tool", "arguments"), WRITES)
def test_no_new_attempt_when_deadline_expires_waiting_for_in_process_lock(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
) -> None:
    """Expire the deadline while waiting to re-acquire `_lock` after sleeping."""
    function = getattr(workspace_module, tool.removesuffix("_file"))
    monkeypatch.setattr(workspace_module, "LOCK_SECONDS", 0.1)
    (workspace / "sub").mkdir()
    target = workspace / "sub" / "a.txt"
    target.write_text("outside")
    workspace_module.open_workspace()
    fd = os.open(target.parent, os.O_RDONLY)
    in_sleep = threading.Event()
    lock_held = threading.Event()
    real_sleep = time.sleep
    real_parent = workspace_module._parent
    parent_calls = 0

    def counting_parent(path: str):
        nonlocal parent_calls
        parent_calls += 1
        return real_parent(path)

    def sleep(_seconds: float) -> None:
        in_sleep.set()
        assert lock_held.wait(timeout=5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            monkeypatch.setattr(time, "sleep", sleep)
            monkeypatch.setattr(workspace_module, "_parent", counting_parent)
            waiting = pool.submit(function, "sub/a.txt", **arguments)
            assert in_sleep.wait(timeout=5)
            with workspace_module._lock:
                lock_held.set()
                fcntl.flock(fd, fcntl.LOCK_UN)
                real_sleep(0.15)
            with pytest.raises(ToolError, match="busy"):
                waiting.result(timeout=30)
        finally:
            os.close(fd)
    assert parent_calls == 1
    assert target.read_text() == "outside"


@pytest.mark.parametrize(("tool", "arguments"), WRITES)
@pytest.mark.parametrize("swapped", ["sub", "secret.txt"])
def test_path_swapped_while_waiting_for_lock_cannot_escape(
    workspace: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
    swapped: str,
) -> None:
    """Swap a directory or file to an outside link while a write waits on `flock`."""
    function = getattr(workspace_module, tool.removesuffix("_file"))
    sub = workspace / "sub"
    sub.mkdir()
    target = sub / "secret.txt"
    target.write_text("outside")
    real_flock = fcntl.flock
    blocked = threading.Event()

    def flock(fd: int, operation: int) -> None:
        try:
            real_flock(fd, operation)
        except BlockingIOError:
            blocked.set()
            raise

    fd = os.open(sub, os.O_RDONLY)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            real_flock(fd, fcntl.LOCK_EX)
            monkeypatch.setattr(fcntl, "flock", flock)
            waiting = pool.submit(function, "sub/secret.txt", **arguments)
            assert blocked.wait(timeout=5)
            victim = sub if swapped == "sub" else target
            with workspace_module._lock:
                victim.rename(workspace / "moved")
                victim.symlink_to(outside if swapped == "sub" else outside / swapped)
        finally:
            os.close(fd)
        with pytest.raises(ToolError, match="outside the workspace"):
            waiting.result(timeout=30)
    assert_untouched(outside)


@pytest.mark.parametrize(("tool", "arguments"), WRITES)
async def test_writes_fail_cleanly_when_flock_is_unsupported(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
) -> None:
    target = workspace / "a.txt"
    target.write_text("outside")

    def unsupported(_fd: int, _operation: int) -> None:
        raise OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP))

    monkeypatch.setattr(fcntl, "flock", unsupported)
    await refused(tool, workspace, "not supported", path="a.txt", **arguments)
    assert target.read_text() == "outside"
    assert [entry.name for entry in workspace.iterdir()] == ["a.txt"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write to any directory")
@pytest.mark.parametrize(("tool", "arguments"), WRITES)
async def test_read_only_directory_can_be_read_but_not_written(
    workspace: Path, tool: str, arguments: dict[str, str]
) -> None:
    (workspace / "a.txt").write_text("outside")
    workspace.chmod(0o555)
    try:
        assert await call("read_file", path="a.txt") == "outside"
        await refused(tool, workspace, "Permission denied", path="a.txt", **arguments)
        assert [entry.name for entry in workspace.iterdir()] == ["a.txt"]
    finally:
        workspace.chmod(0o755)
    assert (workspace / "a.txt").read_text() == "outside"


@pytest.mark.parametrize(
    ("text", "old", "match"),
    [
        ("abc", "x", "not found"),
        ("ab ab", "ab", "more than once"),
        ("aaa", "aa", "more than once"),  # the two matches overlap
        ("abc", "", "must not be empty"),
    ],
)
async def test_edit_needs_exactly_one_match(
    workspace: Path, text: str, old: str, match: str
) -> None:
    (workspace / "a.txt").write_text(text)
    await refused(
        "edit_file", workspace, match, path="a.txt", old_string=old, new_string="z"
    )
    assert (workspace / "a.txt").read_text() == text


@pytest.mark.parametrize(("tool", "arguments"), CALLS)
async def test_refuses_bad_paths(
    workspace: Path, outside: Path, tool: str, arguments: dict[str, str]
) -> None:
    (workspace / "sub").mkdir()
    for path, match in [
        ("../outside/secret.txt", r"'\.\.'"),
        ("sub/../../outside/secret.txt", r"'\.\.'"),
        (str(outside / "secret.txt"), "relative"),
        (str(workspace / "a.txt"), "relative"),
        ("a\0.txt", "NUL"),
        ("", "name a file"),
        (".", "name a file"),
        ("sub/", "name a file"),
        ("sub", "regular file"),
        ("a/" * (MAX_PATH // 2) + "a", "^path is too long"),
        ("a" * 300, "File name too long"),
        ("\ud800", "^path is not valid Unicode"),
        ("missing/a.txt", "No such file"),
    ]:
        await refused(tool, workspace, match, path=path, **arguments)
    assert_untouched(outside)


@pytest.mark.parametrize(("tool", "arguments"), CALLS)
async def test_refuses_links_that_lead_outside(
    workspace: Path, outside: Path, tool: str, arguments: dict[str, str]
) -> None:
    (workspace / "final").symlink_to(outside / "secret.txt")
    (workspace / "final-relative").symlink_to("../outside/secret.txt")
    (workspace / "middle").symlink_to(outside)
    (workspace / "middle-relative").symlink_to("../outside")
    (workspace / "chain").symlink_to("middle")
    (workspace / "prefix").symlink_to(f"{workspace}/../outside")
    (workspace / "dangling").symlink_to(outside / "new.txt")
    # A neighbour whose name starts with the path of the workspace.
    (workspace / "neighbour").symlink_to(f"{workspace}-neighbour/a.txt")
    for path in [
        "final",
        "final-relative",
        "middle/secret.txt",
        "middle-relative/secret.txt",
        "chain/secret.txt",
        "prefix/secret.txt",
        "dangling",
        "neighbour",
    ]:
        await refused(tool, workspace, "outside the workspace", path=path, **arguments)
    assert_untouched(outside)


async def test_follows_links_that_stay_inside(workspace: Path) -> None:
    (workspace / "real").mkdir()
    (workspace / "real" / "a.txt").write_text("one")
    (workspace / "relative").symlink_to("real/../real")
    (workspace / "absolute").symlink_to(workspace / "real" / "a.txt")
    assert await call("read_file", path="relative/a.txt") == "one"
    await call("write_file", path="absolute", content="two")
    assert (workspace / "absolute").is_symlink()
    assert (workspace / "real" / "a.txt").read_text() == "two"
    # Absolute links start again from the root, also below a directory.
    (workspace / "real" / "nested").symlink_to(workspace / "real" / "a.txt")
    (workspace / "real" / "root").symlink_to(workspace)
    assert await call("read_file", path="real/nested") == "two"
    assert await call("read_file", path="real/root/real/a.txt") == "two"


@pytest.mark.parametrize(("tool", "arguments"), CALLS)
async def test_refuses_links_to_directories(
    workspace: Path, tool: str, arguments: dict[str, str]
) -> None:
    (workspace / "sub").mkdir()
    for name, target in [("slash", "sub/"), ("dot", "."), ("up", "sub/..")]:
        (workspace / name).symlink_to(target)
        await refused(
            tool, workspace, "^path is not a regular file", path=name, **arguments
        )


async def test_refuses_link_loops_and_deep_paths(workspace: Path) -> None:
    (workspace / "loop").symlink_to("loop")
    await refused("read_file", workspace, "too many symbolic links", path="loop")
    (workspace / "0").write_text("end")
    for number in range(MAX_LINKS + 1):
        (workspace / str(number + 1)).symlink_to(str(number))
    assert await call("read_file", path=str(MAX_LINKS)) == "end"
    await refused(
        "read_file", workspace, "too many symbolic links", path=str(MAX_LINKS + 1)
    )
    deep = workspace.joinpath(*["d"] * (MAX_DEPTH + 1))
    deep.mkdir(parents=True)
    path = "d/" * (MAX_DEPTH + 1) + "a.txt"
    await refused("read_file", workspace, "too deep", path=path)


@pytest.mark.parametrize(("tool", "arguments"), CALLS)
@pytest.mark.parametrize("swapped", ["sub", "secret.txt"])
async def test_link_swapped_in_during_the_call_cannot_escape(
    workspace: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
    swapped: str,
) -> None:
    """Swap a component for a link right after the tool saw that it is not one."""
    sub = workspace / "sub"
    sub.mkdir()
    (sub / "secret.txt").write_text("outside but inside")
    real_readlink = os.readlink
    swaps = []

    def readlink(path: str, *, dir_fd: int | None = None) -> str:
        try:
            return real_readlink(path, dir_fd=dir_fd)
        except OSError:
            if path == swapped and not swaps:
                swaps.append(path)
                victim = sub if swapped == "sub" else sub / swapped
                victim.rename(workspace / "moved")
                victim.symlink_to(outside if swapped == "sub" else outside / swapped)
            raise

    monkeypatch.setattr(os, "readlink", readlink)
    with pytest.raises(ToolError):
        await call(tool, path="sub/secret.txt", **arguments)
    assert swaps
    assert_untouched(outside)


@pytest.mark.parametrize(("tool", "arguments"), CALLS)
@pytest.mark.parametrize("kind", ["link", "hardlink", "fifo"])
async def test_file_swapped_right_before_the_open_cannot_escape(
    workspace: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
    kind: str,
) -> None:
    if tool == "read_file" and kind == "hardlink":
        pytest.skip("reading a hard link is allowed")
    target = workspace / "a.txt"
    target.write_text("outside but inside")
    real_open = os.open
    swaps = []

    def swapping_open(path: str, flags: int, *args: int, **kwargs: int) -> int:
        if path == "a.txt" and not swaps:
            swaps.append(path)
            target.unlink()
            if kind == "link":
                target.symlink_to(outside / "secret.txt")
            elif kind == "hardlink":
                target.hardlink_to(outside / "secret.txt")
            else:
                os.mkfifo(target)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapping_open)
    with pytest.raises(ToolError):
        await call(tool, path="a.txt", **arguments)
    assert swaps
    assert_untouched(outside)


async def test_edit_refuses_a_file_replaced_during_the_call(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = workspace / "a.txt"
    target.write_text("one")
    real_fchmod = os.fchmod

    def fchmod(fd: int, mode: int) -> None:
        real_fchmod(fd, mode)
        (workspace / "b.txt").write_text("concurrent")
        (workspace / "b.txt").rename(target)

    monkeypatch.setattr(os, "fchmod", fchmod)
    await refused(
        "edit_file",
        workspace,
        "changed",
        path="a.txt",
        old_string="one",
        new_string="two",
    )
    assert target.read_text() == "concurrent"
    assert [entry.name for entry in workspace.iterdir()] == ["a.txt"]


async def test_edit_refuses_a_file_changed_in_place_during_the_call(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = workspace / "a.txt"
    target.write_text("one")
    real_fchmod = os.fchmod

    def fchmod(fd: int, mode: int) -> None:
        real_fchmod(fd, mode)
        with target.open("a") as file:
            file.write(" more")
        # The temporary file is gone too; the reason given must not change.
        for entry in workspace.glob(".toolkit-*"):
            entry.unlink()

    monkeypatch.setattr(os, "fchmod", fchmod)
    await refused(
        "edit_file",
        workspace,
        "changed",
        path="a.txt",
        old_string="one",
        new_string="two",
    )
    assert target.read_text() == "one more"


@pytest.mark.parametrize(("tool", "arguments"), WRITES)
async def test_hard_link_made_during_the_call_keeps_the_old_text(
    workspace: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
) -> None:
    target = workspace / "a.txt"
    target.write_text("outside")
    real_fchmod = os.fchmod

    def fchmod(fd: int, mode: int) -> None:
        real_fchmod(fd, mode)
        (outside / "late").hardlink_to(target)

    monkeypatch.setattr(os, "fchmod", fchmod)
    await call(tool, path="a.txt", **arguments)
    assert target.read_text() == "new"
    assert (outside / "late").read_text() == "outside"


@pytest.mark.parametrize(("tool", "arguments"), CALLS)
def test_calls_leave_no_descriptor_open(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
) -> None:
    function = getattr(workspace_module, tool.removesuffix("_file"))
    (workspace / "sub").mkdir()
    (workspace / "sub" / "a.txt").write_text("outside")
    (workspace / "back").symlink_to("sub/..")
    os.mkfifo(workspace / "sub" / "fifo")
    workspace_module.open_workspace()
    before = len(os.listdir("/dev/fd"))
    function("back/sub/a.txt", **arguments)
    for path in ["sub/missing/a.txt", "sub/fifo"]:
        with pytest.raises(ToolError):
            function(path, **arguments)
    if tool != "read_file":
        monkeypatch.setattr(workspace_module, "LOCK_SECONDS", 0.01)
        lock_fd = os.open(workspace / "sub", os.O_RDONLY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            with pytest.raises(ToolError, match="busy"):
                function("sub/a.txt", **arguments)
        finally:
            os.close(lock_fd)
    assert len(os.listdir("/dev/fd")) == before


@pytest.mark.parametrize(
    ("tool", "arguments", "failing"),
    [
        *((tool, arguments, 1) for tool, arguments in CALLS),
        ("write_file", {"content": "new"}, 2),
    ],
)
def test_failing_fstat_leaves_no_descriptor_open(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, str],
    failing: int,
) -> None:
    """Fail the check in `_open_file` (1) or the one `write` makes after it (2)."""
    function = getattr(workspace_module, tool.removesuffix("_file"))
    target = workspace / "a.txt"
    target.write_text("outside")
    workspace_module.open_workspace()
    real_fstat = os.fstat
    calls = []

    def fstat(fd: int) -> os.stat_result:
        calls.append(fd)
        if len(calls) == failing:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_fstat(fd)

    before = len(os.listdir("/dev/fd"))
    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", fstat)
        with pytest.raises(ToolError, match=os.strerror(errno.EIO)):
            function("a.txt", **arguments)
    assert len(calls) == failing
    assert len(os.listdir("/dev/fd")) == before
    assert target.read_text() == "outside"


@pytest.mark.parametrize("failing", ["fstat", "stat"])
def test_open_workspace_failing_stat_raises_tool_error_without_leaking_fd(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    close_workspace()
    before = len(os.listdir("/dev/fd"))

    def fail(*_args: object, **_kwargs: object) -> os.stat_result:
        raise OSError(errno.EIO, os.strerror(errno.EIO), "/secret-path")

    with monkeypatch.context() as patch:
        patch.setattr(os, failing, fail)
        with pytest.raises(ToolError) as caught:
            workspace_module.open_workspace()
    assert (
        str(caught.value)
        == f"TOOLKIT_WORKSPACE_ROOT cannot be opened: {os.strerror(errno.EIO)}"
    )
    assert len(os.listdir("/dev/fd")) == before


async def test_root_may_be_a_link(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = workspace.parent / "link"
    link.symlink_to(workspace)
    monkeypatch.setenv("TOOLKIT_WORKSPACE_ROOT", str(link))
    await call("write_file", path="a.txt", content="one")
    (workspace / "absolute").symlink_to(workspace / "a.txt")
    assert await call("read_file", path="absolute") == "one"


async def test_root_ancestor_swapped_for_a_link_is_refused(
    workspace: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Swap a parent of the root for a link right after the root was resolved."""
    parent = workspace / "parent"
    (parent / "root").mkdir(parents=True)
    (outside / "root").mkdir()
    (outside / "root" / "a.txt").write_text(SECRET)
    monkeypatch.setenv("TOOLKIT_WORKSPACE_ROOT", str(parent / "root"))
    real_realpath = os.path.realpath
    swaps = []

    def realpath(path: str) -> str:
        resolved = real_realpath(path)
        if path == str(parent / "root") and not swaps:
            swaps.append(path)
            parent.rename(workspace / "moved")
            parent.symlink_to(outside)
        return resolved

    monkeypatch.setattr(os.path, "realpath", realpath)
    await refused("read_file", workspace, "cannot be opened", path="a.txt")
    assert swaps


async def test_root_ancestors_need_only_search_permission(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = workspace / "parent"
    (parent / "root").mkdir(parents=True)
    (parent / "root" / "a.txt").write_text("one")
    monkeypatch.setenv("TOOLKIT_WORKSPACE_ROOT", str(parent / "root"))
    parent.chmod(0o111)
    try:
        assert await call("read_file", path="a.txt") == "one"
    finally:
        parent.chmod(0o755)


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="the test above covers this")
@pytest.mark.skipif(os.geteuid() == 0, reason="root may read any directory")
def test_root_ancestors_are_opened_with_o_search_without_o_path(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Load the module as on macOS, with O_PATH standing in for O_SEARCH."""
    monkeypatch.setattr(os, "O_SEARCH", os.O_PATH, raising=False)
    monkeypatch.delattr(os, "O_PATH")
    spec = importlib.util.spec_from_file_location("macos", workspace_module.__file__)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    parent = workspace / "parent"
    (parent / "root").mkdir(parents=True)
    (parent / "root" / "a.txt").write_text("one")
    monkeypatch.setenv("TOOLKIT_WORKSPACE_ROOT", str(parent / "root"))
    parent.chmod(0o111)
    try:
        assert module.read("a.txt") == "one"
    finally:
        parent.chmod(0o755)
        module.close_workspace()


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write any file")
@pytest.mark.parametrize(("tool", "arguments"), WRITES)
async def test_writes_refuse_read_only_files(
    workspace: Path, tool: str, arguments: dict[str, str]
) -> None:
    """The rename alone would replace them: it only needs a writable directory."""
    target = workspace / "a.txt"
    target.write_text("outside")
    target.chmod(0o444)
    await refused(tool, workspace, "Permission denied", path="a.txt", **arguments)
    assert target.read_text() == "outside"


@pytest.mark.parametrize(("tool", "arguments"), WRITES)
async def test_writes_refuse_hardlinks(
    workspace: Path, outside: Path, tool: str, arguments: dict[str, str]
) -> None:
    (workspace / "hard").hardlink_to(outside / "secret.txt")
    await refused(tool, workspace, "hard link", path="hard", **arguments)
    assert_untouched(outside)


@pytest.mark.parametrize(("tool", "arguments"), CALLS)
async def test_refuses_fifos(
    workspace: Path, tool: str, arguments: dict[str, str]
) -> None:
    os.mkfifo(workspace / "fifo")
    await refused(tool, workspace, "regular file", path="fifo", **arguments)


async def test_size_limits(workspace: Path) -> None:
    target = workspace / "a.txt"
    full = "x" * (MAX_BYTES - 1) + "y"
    await call("write_file", path="a.txt", content=full)
    assert await call("read_file", path="a.txt") == full

    # Counted in bytes, not characters.
    for content in [full + "x", "\u00e9" * (MAX_BYTES // 2 + 1)]:
        await refused(
            "write_file", workspace, "too large", path="a.txt", content=content
        )
    for old, new in [("y", "yy"), ("y", full + "x"), (full + "x", "y")]:
        await refused(
            "edit_file",
            workspace,
            "too large",
            path="a.txt",
            old_string=old,
            new_string=new,
        )
    assert target.read_text() == full

    with target.open("a") as file:
        file.write("x")
    await refused("read_file", workspace, "too large", path="a.txt")
    await refused(
        "edit_file",
        workspace,
        "too large",
        path="a.txt",
        old_string="y",
        new_string="",
    )


async def test_refuses_text_that_is_not_unicode(workspace: Path) -> None:
    (workspace / "a.txt").write_text("one")
    for tool, arguments in [
        ("write_file", {"content": "\ud800"}),
        ("edit_file", {"old_string": "\ud800", "new_string": ""}),
        ("edit_file", {"old_string": "one", "new_string": "\ud800"}),
    ]:
        await refused(tool, workspace, "not valid Unicode", path="a.txt", **arguments)
    assert (workspace / "a.txt").read_text() == "one"


async def test_unexpected_errors_are_masked(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(path: str) -> str:
        raise RuntimeError(f"{workspace}/{path}")

    monkeypatch.setattr(workspace_module, "read", fail)
    await refused("read_file", workspace, "read_file", path="a.txt")


@pytest.mark.parametrize(
    ("arguments", "match"),
    [
        ({"path": "/workspace/a.txt"}, "content: Missing required argument"),
        ({"path": ["/workspace/a.txt"], "content": ""}, "path: .*valid string"),
        (
            {"path": "a.txt", "content": "", "/workspace/a.txt": "/workspace"},
            "Unexpected keyword argument",
        ),
    ],
)
async def test_invalid_arguments_are_not_repeated_in_the_error(
    workspace: Path, arguments: dict[str, object], match: str
) -> None:
    async with Client(mcp) as client:
        with pytest.raises(ToolError, match=match) as caught:
            await client.call_tool("write_file", arguments)
    assert "/" not in str(caught.value)
    assert list(workspace.iterdir()) == []


@pytest.mark.parametrize(
    ("root", "match"),
    [
        ("/", "filesystem root"),
        ("//", "filesystem root"),
        ("/usr/..", "filesystem root"),
        ("relative", "absolute"),
        ("/nonexistent-toolkit-root", "cannot be opened"),
    ],
)
def test_bad_root_is_refused_at_startup(root: str, match: str) -> None:
    command = Path(sys.executable).parent / "toolkit-mcp-server"
    result = subprocess.run(
        [str(command)],
        env={**os.environ, "TOOLKIT_WORKSPACE_ROOT": root},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    assert result.stdout == ""
    assert match in result.stderr
    assert "/" not in result.stderr


async def test_bad_root_is_refused_on_first_use(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (workspace / "file").write_text("")
    for root in ["/", str(workspace / "missing"), str(workspace / "file")]:
        monkeypatch.setenv("TOOLKIT_WORKSPACE_ROOT", root)
        close_workspace()
        await refused("read_file", workspace, "TOOLKIT_WORKSPACE_ROOT", path="a.txt")
