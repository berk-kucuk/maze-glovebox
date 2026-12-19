"""One file, opened in one Glovebox, for as long as its app stays open.

A session is a process of its own (`maze-glovebox --run FILE`), started
detached by the window, by Dolphin's right-click entry or by the command
line. It:

  1. lists itself in sessions/<id>.json so the window can show and close it;
  2. reads the file once into memory (a memfd) — the original is never
     touched again;
  3. starts the app in the box, whose home is a tmpfs of its own that bwrap
     fills with that copy; an app that turns out to speak only X11 is
     restarted once with a separate X11 window of its own (x11run.sh);
  4. when the app is gone, the box's home — the copy and anything the app
     wrote — is gone with it; the session deletes its small host folder
     (identity, theme copies, Wayland socket) and its entry.

Closing a session (SIGTERM) ends the app with it: bwrap runs with
--die-with-parent.
"""
from __future__ import annotations

import collections
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from mazeglovebox.core import paths, sandbox
from mazeglovebox.core.handlers import Handler

# An app that exits this fast, unsuccessfully, complaining about the display,
# could not open a Wayland window: try again with a separate X11 window.
_RETRY_WINDOW = 8.0
_X11_HINTS = ("could not connect to display", "cannot open display", "xcb",
              "no display", "unable to open display", "can't open display",
              "could not connect to any x display")


_ID = re.compile(r"[0-9a-f]{1,32}")
_STDERR_TAIL = 8000


class SessionError(Exception):
    """reason: no_wayland | no_bwrap | too_big | unreadable | unusable_app"""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


@dataclass
class Record:
    id: str
    pid: int
    file: str
    app: str
    mode: str = "wayland"
    started: float = field(default_factory=time.time)
    # The kernel's start time of `pid`: a pid reused by another process after
    # a crash has a different one, so a stale entry is never taken for live.
    pid_start: str = ""

    def write(self) -> None:
        d = paths.sessions_dir(create=True)
        tmp = d / f".{self.id}.tmp"
        tmp.write_text(json.dumps(self.__dict__))
        os.replace(tmp, d / f"{self.id}.json")

    def remove(self) -> None:
        try:
            (paths.sessions_dir() / f"{self.id}.json").unlink()
        except FileNotFoundError:
            pass


def list_sessions() -> list[Record]:
    """Live sessions. An entry whose process is gone (crash, kill -9) is
    stale: its folder and entry are cleaned up here."""
    out = []
    d = paths.sessions_dir()
    try:
        files = sorted(d.glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            r = Record(**json.loads(f.read_text()))
        except (OSError, ValueError, TypeError):
            continue
        # The id becomes a path below: only what secrets.token_hex makes.
        if not isinstance(r.id, str) or not _ID.fullmatch(r.id) or f.stem != r.id \
                or not isinstance(r.pid, int) or r.pid <= 0:
            f.unlink(missing_ok=True)
            continue
        if _alive(r):
            out.append(r)
        else:
            r.remove()
            shutil.rmtree(paths.run_dir() / "boxes" / r.id, ignore_errors=True)
    # A session lists itself before it makes its box folder, so a folder with
    # no live entry is left over from a session that was killed.
    live = {r.id for r in out}
    try:
        leftovers = [b for b in (paths.run_dir() / "boxes").iterdir() if b.name not in live]
    except OSError:
        leftovers = []
    for b in leftovers:
        if b.is_dir() and not b.is_symlink():
            shutil.rmtree(b, ignore_errors=True)
    return out


def process_start(pid: int) -> str:
    """Field 22 of /proc/PID/stat: when the process started, in clock ticks."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""


def _alive(r: "Record") -> bool:
    start = process_start(r.pid)
    return bool(start) and start == r.pid_start


def close(session_id: str) -> bool:
    for r in list_sessions():
        if r.id == session_id:
            try:
                os.kill(r.pid, signal.SIGTERM)
                return True
            except OSError:
                return False
    return False


def check_system() -> None:
    if not shutil.which("bwrap"):
        raise SessionError("no_bwrap")
    if not sandbox.wayland_socket():
        raise SessionError("no_wayland")


def _copy_limit() -> int:
    """The largest file a box takes: the copy lives in RAM twice (the memfd
    here and the box's home), and the app needs room of its own."""
    avail = 0
    try:
        with open("/proc/meminfo") as f:
            avail = next(int(l.split()[1]) for l in f if l.startswith("MemAvailable:")) * 1024
    except (OSError, StopIteration, ValueError):
        pass
    limit = sandbox.box_memory() // 2
    return min(limit, avail // 3) if avail else limit


def box_name(name: str) -> str:
    """The copy's name in the box's home: the original's, unless it would
    take the place of the theme files copied in beside it."""
    return "_" + name if name in sandbox.theme_roots() else name


def stage_file(src: Path) -> tuple[int, str]:
    """Read the file once into a memfd. Returns (fd, its name in the box).

    The fd is close-on-exec and at offset 0; the caller closes it."""
    # Opened once, without blocking, and every check made on what was opened
    # (audit GB5): a path checked and then copied by name could be swapped for
    # a FIFO in between, and copying a FIFO waits forever. Kernel files under
    # /proc and /sys look like regular files but are not documents (and report
    # size 0, which would defeat the size check).
    real = os.path.realpath(src)
    if real.startswith(("/proc/", "/sys/", "/dev/")):
        raise SessionError("unreadable", f"{real} is not a file on disk")
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as e:
        raise SessionError("unreadable", str(e)) from e
    copy = -1
    try:
        with os.fdopen(fd, "rb") as fin:
            st = os.fstat(fin.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise SessionError("unreadable", f"{real} is not a regular file")
            os.set_blocking(fin.fileno(), True)
            limit = _copy_limit()
            if st.st_size > limit:
                raise SessionError("too_big", f"{st.st_size} bytes")
            copy = os.memfd_create("glovebox-copy", os.MFD_CLOEXEC)
            copied = 0
            while chunk := fin.read(1024 * 1024):
                copied += len(chunk)
                if copied > limit:          # grew while being copied
                    raise SessionError("too_big", f"more than {limit} bytes")
                view = memoryview(chunk)
                while view:
                    view = view[os.write(copy, view):]
        os.lseek(copy, 0, os.SEEK_SET)
        return copy, box_name(src.name)
    except OSError as e:
        if copy >= 0:
            os.close(copy)
        raise SessionError("unreadable", str(e)) from e
    except BaseException:
        if copy >= 0:
            os.close(copy)
        raise


class _Tail(threading.Thread):
    """Reads a pipe to its end and keeps only the last _STDERR_TAIL bytes:
    an app in the box can print without end, and none of it may pile up
    outside the box's memory ceiling."""

    def __init__(self, pipe):
        super().__init__(daemon=True)
        self.pipe = pipe
        self.buf: collections.deque[bytes] = collections.deque()
        self.size = 0
        self.start()

    def run(self) -> None:
        try:
            while chunk := self.pipe.read1(65536):
                self.buf.append(chunk)
                self.size += len(chunk)
                while self.size - len(self.buf[0]) >= _STDERR_TAIL:
                    self.size -= len(self.buf.popleft())
        except (OSError, ValueError):
            pass

    def text(self) -> str:
        self.join(2)
        return b"".join(self.buf)[-_STDERR_TAIL:].decode(errors="replace")


def _sandboxed_wayland(box: Path, handler: Handler, sid: str):
    """A Wayland socket the compositor knows is the box's (audit GB3), or
    None to use the session's own — on a compositor without
    security-context-v1, where the box then works as before."""
    from mazeglovebox.core import wlcontext
    real = sandbox.wayland_socket()
    if not real:
        return None
    app_id = "org.mazelinux.glovebox." + "".join(
        c if c.isalnum() else "_" for c in Path(handler.desktop_id).stem)[:60]
    try:
        return wlcontext.create(real, box / "wl.sock", app_id, sid)
    except (wlcontext.Unsupported, OSError):
        return None


def _looks_like_x11_only(stderr: str) -> bool:
    low = stderr.lower()
    return any(h in low for h in _X11_HINTS)


def run(file: str | Path, handler: Handler, force_x11: bool = False,
        notify=None) -> int:
    """Open `file` with `handler` in a Glovebox and wait for it to close."""
    notify = notify or (lambda *_a, **_k: None)
    check_system()
    if not handler.usable:
        raise SessionError("unusable_app", handler.reason)
    src = Path(file).resolve()
    if not src.is_file():
        raise SessionError("unreadable", str(src))

    sid = secrets.token_hex(5)
    boxes = paths.run_dir(create=True) / "boxes"
    boxes.mkdir(mode=0o700, exist_ok=True)
    box = boxes / sid
    record = Record(id=sid, pid=os.getpid(), file=str(src), app=handler.name,
                    mode="x11" if force_x11 else "wayland",
                    pid_start=process_start(os.getpid()))
    stop = {"flag": False}
    proc: subprocess.Popen | None = None
    copy = -1

    def on_term(_sig, _frame) -> None:
        stop["flag"] = True
        if proc is not None and proc.poll() is None:
            proc.terminate()
    old = {s: signal.signal(s, on_term) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}

    wl = None
    try:
        # Listed first, then the folder made: list_sessions removes box
        # folders that have no live entry (left by a killed session).
        record.write()
        copy, name = stage_file(src)
        box.mkdir(mode=0o700)
        wl = _sandboxed_wayland(box, handler, sid)
        inside = f"{sandbox.HOME}/{name}"
        notify("opened", app=handler.name, file=src.name)
        x11 = force_x11
        while not stop["flag"]:
            filt = sandbox.seccomp_filter()
            try:
                os.lseek(copy, 0, os.SEEK_SET)
                argv = sandbox.limited(sandbox.bwrap_argv(
                    box, handler.argv(inside), x11=x11, seccomp_fd=filt,
                    wayland=str(wl.socket_path) if wl else None, files={name: copy}))
                started = time.time()
                proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, pass_fds=(filt, copy))
            finally:
                os.close(filt)          # bwrap has read it, or has its own copy
            # Close asked for while the box was being set up: on_term found no
            # process to end, so end it now.
            if stop["flag"]:
                proc.terminate()
            tail = _Tail(proc.stderr)
            code = proc.wait()
            stderr = tail.text()
            proc.stderr.close()
            if (not x11 and not stop["flag"] and code != 0
                    and time.time() - started < _RETRY_WINDOW
                    and _looks_like_x11_only(stderr)):
                x11 = True
                record.mode = "x11"
                record.write()
                continue
            if code not in (0, None) and not stop["flag"] and time.time() - started < _RETRY_WINDOW:
                lines = stderr.strip().splitlines()
                notify("failed", app=handler.name,
                       detail=lines[-1][:200] if lines else f"exit {code}")
            return 0 if stop["flag"] else code
        return 0
    finally:
        for s, h in old.items():
            signal.signal(s, h)
        if copy >= 0:
            os.close(copy)
        if wl is not None:
            wl.close()
        shutil.rmtree(box, ignore_errors=True)
        record.remove()
