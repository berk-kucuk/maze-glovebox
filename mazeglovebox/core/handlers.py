"""Which app opens a file inside the Glovebox.

The user's own default for the file type comes first (what Dolphin would
open it with), then every other installed app that declares the type. An app
is only offered if it can actually run inside the box:

  * its program must live under /usr or /opt — the only parts of the system
    the box sees;
  * it must not be a Flatpak or Snap: those start through their own runtime
    and portal services, which do not exist inside the box.
"""
from __future__ import annotations

import mimetypes
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

_FIELD_CODES = {"%d", "%D", "%n", "%N", "%i", "%c", "%k", "%v", "%m"}
_FILE_CODES = {"%f", "%F", "%u", "%U"}
# The box's PATH (sandbox.bwrap_argv): a program found elsewhere on the
# user's PATH is put in by its full path.
_BOX_PATH = ("/usr/local/bin", "/usr/bin", "/opt/bin")
SYSTEM_PREFIXES = ("/usr/", "/opt/")


@dataclass
class Handler:
    desktop_id: str
    name: str
    path: str
    exec_line: str
    icon: str = ""
    mimes: list[str] = field(default_factory=list)
    reason: str = ""            # why it cannot run in the box; "" = it can
    hidden: bool = False        # NoDisplay: a helper entry, not an app in the menu
    program: str = ""           # full path of the program, as the box sees it

    @property
    def usable(self) -> bool:
        return not self.reason

    def argv(self, file_in_box: str) -> list[str]:
        """The command line with the file put where the Exec line wants it."""
        args = shlex.split(self.exec_line)
        out, placed = [], False
        for i, a in enumerate(args):
            if a in _FIELD_CODES or (a in _FILE_CODES and placed):
                continue
            expanded, used = _expand(a, None if placed else file_in_box)
            placed = placed or used
            if i == _program_index(args) and self.program and not os.path.isabs(expanded):
                expanded = self.program
            out.append(expanded)
        if not placed:
            out.append(file_in_box)
        return out


def _expand(arg: str, file: str | None) -> tuple[str, bool]:
    """Field codes inside one argument (``--open=%f``): %% is a percent sign,
    a file code is the file (once), any other code is dropped."""
    out, used, i = [], False, 0
    while i < len(arg):
        c = arg[i]
        if c == "%" and i + 1 < len(arg):
            code = arg[i:i + 2]
            if code == "%%":
                out.append("%")
            elif code in _FILE_CODES and file is not None and not used:
                out.append(file)
                used = True
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out), used


def _program_index(args: list[str]) -> int:
    """Where the program is: first, or after ``env`` and its settings."""
    if args and args[0] == "env":
        for i, a in enumerate(args[1:], 1):
            if "=" not in a and not a.startswith("-"):
                return i
        return len(args)
    return 0


def desktop_dirs() -> list[Path]:
    data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    dirs = [data_home] + (os.environ.get("XDG_DATA_DIRS") or
                          "/usr/local/share:/usr/share").split(":")
    return [Path(d) / "applications" for d in dirs if d]


def _read_entry(path: Path, lang: str) -> dict | None:
    fields: dict[str, str] = {}
    in_entry = False
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if line.startswith("["):
                    if in_entry:
                        break
                    in_entry = line == "[Desktop Entry]"
                    continue
                if in_entry and "=" in line:
                    k, v = line.split("=", 1)
                    fields.setdefault(k.strip(), v.strip())
    except OSError:
        return None
    if fields.get("Type", "Application") != "Application" or not fields.get("Exec"):
        return None
    if fields.get("Hidden") == "true":
        return None
    fields["_name"] = fields.get(f"Name[{lang}]") or fields.get("Name") or path.stem
    return fields


def _resolve(exec_line: str) -> tuple[str, str]:
    """(why it cannot run in the box or "", the program's path in the box)."""
    try:
        args = shlex.split(exec_line)
    except ValueError:
        return "unreadable", ""
    if not args:
        return "unreadable", ""
    i = _program_index(args)
    prog = args[i] if i < len(args) else ""
    base = os.path.basename(prog)
    if base in ("flatpak", "snap") or "/snap/" in prog:
        return "sandboxed_package", ""
    if not prog:
        found = ""
    elif os.path.isabs(prog):
        found = prog
    else:
        found = shutil.which(prog) or ""
    if not found:
        return "missing", ""
    real = os.path.realpath(found)
    if not real.startswith(SYSTEM_PREFIXES):
        return "outside_system", ""
    # Keep the name the program was called by (some look at argv[0]) when the
    # box sees it at that path; a link from ~/.local/bin is not in the box.
    if os.path.isabs(found) and found.startswith(SYSTEM_PREFIXES):
        in_box = found
    else:
        in_box = real
    if not os.path.isabs(prog) and os.path.dirname(in_box) in _BOX_PATH \
            and shutil.which(prog, path=os.pathsep.join(_BOX_PATH)) == in_box:
        in_box = ""             # found the same way inside: leave it as written
    return "", in_box


def _unusable_reason(exec_line: str) -> str:
    return _resolve(exec_line)[0]


def handler_from_desktop(path: str | Path, lang: str = "en") -> Handler | None:
    path = Path(path)
    f = _read_entry(path, lang)
    if f is None:
        return None
    reason, program = _resolve(f["Exec"])
    return Handler(desktop_id=path.name, name=f["_name"], path=str(path),
                   exec_line=f["Exec"], icon=f.get("Icon", ""),
                   mimes=[m for m in f.get("MimeType", "").split(";") if m],
                   reason=reason, program=program,
                   hidden=f.get("NoDisplay") == "true")


def find_desktop(desktop_id: str) -> Path | None:
    for d in desktop_dirs():
        p = d / desktop_id
        if p.is_file():
            return p
    return None


# Run inside a box: the shared-mime-info database (what Dolphin uses) through
# Qt, then libmagic's `file` where Qt is not there.
_SNIFF_QT = ("from PyQt6.QtCore import QMimeDatabase\n"
             "import sys\n"
             "print(QMimeDatabase().mimeTypeForFile(sys.argv[1]).name())\n")


def _valid_mime(out: str) -> str:
    out = out.strip().split(";")[0]
    if out.count("/") == 1 and all(c.isalnum() or c in "/.+-_" for c in out):
        return out
    return ""


def _sniff_in_box(path: str) -> str:
    """Read the file's type inside a throwaway box: the file is hostile, and
    the magic parsers (shared-mime-info, libmagic) are code that reads it.
    The box has no network, no home and only this file, read-only."""
    from mazeglovebox.core import sandbox
    if not shutil.which("bwrap"):
        return ""
    name = os.path.basename(path) or "file"
    inside = f"/f/{name}"
    try:
        filt = sandbox.seccomp_filter()
    except RuntimeError:
        return ""
    base = ["bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
            "--seccomp", str(filt), "--die-with-parent", "--new-session",
            "--cap-drop", "ALL",
            "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/opt", "/opt",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib", "/lib64",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--dir", "/f", "--ro-bind", path, inside,
            "--clearenv", "--setenv", "PATH", "/usr/bin", "--setenv", "HOME", "/tmp",
            "--setenv", "QT_QPA_PLATFORM", "offscreen", "--"]
    cmds = []
    py = sys.executable
    if py and os.path.realpath(py).startswith(SYSTEM_PREFIXES) and py.startswith(SYSTEM_PREFIXES):
        cmds.append([py, "-I", "-c", _SNIFF_QT, inside])
    cmds.append(["file", "--brief", "--mime-type", "--", inside])
    try:
        for cmd in cmds:
            try:
                r = subprocess.run(base + cmd, capture_output=True, text=True,
                                   timeout=10, pass_fds=(filt,), stdin=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                continue
            # Qt's answer for "could not tell" is the default; libmagic may know.
            out = _valid_mime(r.stdout) if r.returncode == 0 else ""
            if out and out != "application/octet-stream":
                return out
        return ""
    finally:
        os.close(filt)


def mime_type(path: str | Path) -> str:
    """The file's MIME type the way the desktop sees it."""
    path = os.path.abspath(path)
    found = _sniff_in_box(path)
    if found:
        return found
    # By name only: nothing here reads the file.
    guess, _ = mimetypes.guess_type(path)
    return guess or "application/octet-stream"


def default_desktop_id(mime: str) -> str:
    if not shutil.which("xdg-mime"):
        return ""
    try:
        return subprocess.run(["xdg-mime", "query", "default", mime],
                              capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _parents(mime: str) -> list[str]:
    """Broader types an app may declare instead: text/x-python → text/plain."""
    out = [mime]
    major = mime.split("/")[0]
    if major == "text" and mime != "text/plain":
        out.append("text/plain")
    if mime in ("application/json", "application/xml", "application/x-shellscript",
                "application/javascript", "application/x-yaml"):
        out.append("text/plain")
    return out


def handlers_for(path: str | Path, lang: str = "en") -> tuple[str, list[Handler]]:
    """(mime type, handlers) — the default first, unusable ones last."""
    mime = mime_type(path)
    wanted = set(_parents(mime))
    seen: dict[str, Handler] = {}
    for d in desktop_dirs():
        try:
            files = sorted(d.glob("*.desktop"))
        except OSError:
            continue
        for f in files:
            if f.name in seen:
                continue
            h = handler_from_desktop(f, lang)
            if h is not None and wanted.intersection(h.mimes):
                seen[f.name] = h
    default = default_desktop_id(mime)
    if default and default not in seen:
        p = find_desktop(default)
        h = handler_from_desktop(p, lang) if p else None
        if h is not None:
            seen[default] = h

    # Menu-hidden entries (KParts helpers and the like) are only offered when
    # the user chose one as the default; otherwise the same app shows twice.
    found = [h for h in seen.values() if not h.hidden or h.desktop_id == default]

    def rank(h: Handler) -> tuple:
        return (not h.usable, h.desktop_id != default, h.name.lower())
    return mime, sorted(found, key=rank)
