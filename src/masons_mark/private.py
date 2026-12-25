"""What git ignores, given to one check as its own: a Python environment, `node_modules`, a file with settings.

A link to the shared one is not enough. A package that is installed "editable" points back to the shared folder, so the check would
test everybody's lines, and an install during the check would change the environment for everybody. So each folder is made again
from hard links, which takes about a second for a large environment. What a command may write in place is copied, and so is every folder that
is no environment and no `node_modules`: a database or a build is written in place. The scripts and the editable packages of an
environment then point to the copy.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

WATCH = Path(__file__).resolve().parent / "watch"
MAX_TEXT = 1 << 20              # a larger file in `bin` is a program
MAX_SHEBANG = 120               # Linux reads 127 bytes of the first line
KEPT_LINKED = {".pnpm", ".bin"}   # in node_modules; the other hidden folders there are caches, written in place
_INTERPRETER = re.compile(rb"/[^'\"\n]*/python[0-9.]*")
_POINTERS = re.compile(r".*\.(pth|egg-link)|.*editable.*\.py|__editable__.*")


@dataclass
class Moves:
    """Where the shared things are, and where this check has them."""
    shared: str                                     # the shared folder, resolved
    copy: str
    ignored: Callable[[str], bool]                  # whether git ignores this path of the shared folder
    pairs: list[tuple[str, str]] = field(default_factory=list)      # (before, now), as text
    copied: bool = False                            # the disk of the copy is another one, so nothing could be linked

    def add(self, now: str, *before: str) -> None:
        self.pairs += [(b, now) for b in dict.fromkeys(before)]

    def text(self, data: bytes, lacking: bool = True) -> bytes:
        """`data` with every old path as the new one, the longest first. Without `lacking`, what git ignores and the copy lacks keeps its old one."""
        known = {os.fsencode(b): os.fsencode(n) for b, n in self.pairs}
        pattern = b"|".join(re.escape(b) for b in sorted(known, key=len, reverse=True))

        def now(found: re.Match[bytes]) -> bytes:
            new = os.fsdecode(known[found[1]] + found[2])
            kept = not lacking and inside(new, self.copy) and not os.path.lexists(new) and self.ignored(os.path.relpath(new, self.copy))
            return found[0] if kept else os.fsencode(new)
        return re.sub(b"(" + pattern + rb")(?=[/\"'\s:;,)\]}&|<>`]|$)([^\"'\s:;,)\]}&|<>`]*)", now, data)

    def path(self, line: str, base: str) -> str:
        """Where a folder named in a `.pth` file is now. One that git ignores is not in the copy: it stays, and is reported when it is used."""
        real = os.path.realpath(os.path.join(base, line))
        if inside(real, self.shared):
            there = self.copy + real[len(self.shared):]
            return there if os.path.exists(there) or not self.ignored(os.path.relpath(real, self.shared)) else real
        return line if os.path.isabs(line) else real


def inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + os.sep)


def is_environment(folder: str | os.PathLike[str]) -> bool:
    return os.path.isfile(os.path.join(folder, "pyvenv.cfg"))


def take(source: str, target: str, moves: Moves) -> None:
    """Make `source` again at `target`: a file as a copy, a folder from hard links."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    real = os.path.realpath(source)
    if not os.path.isdir(real):
        shutil.copy2(real, target)
        return
    environment = is_environment(real)
    moves.add(target, source, real)
    _tree(real, target, "", _env_copies if environment else _node_copies if os.path.basename(real) == "node_modules" else lambda rel: True, moves)
    if environment:
        _point(real, target, moves)


def _env_copies(rel: str) -> bool:
    """Files of an environment that an installer writes in place, or that say where something is."""
    parts = rel.split(os.sep)
    if parts[0] in ("bin", "pyvenv.cfg"):
        return True
    at = parts.index("site-packages") if "site-packages" in parts else len(parts)
    return len(parts) == at + 2 or (len(parts) > at + 2 and parts[at + 1].endswith((".dist-info", ".egg-info")))


def _node_copies(rel: str) -> bool:
    first = rel.split(os.sep, 1)[0]
    return first.startswith(".") and first not in KEPT_LINKED


def _tree(source: str, target: str, rel: str, copies: Callable[[str], bool], moves: Moves) -> None:
    os.mkdir(target)
    with os.scandir(source) as found:
        for entry in found:
            here, there = os.path.join(rel, entry.name), os.path.join(target, entry.name)
            if entry.is_symlink():
                os.symlink(_leads(entry.path, moves), there)
            elif entry.is_dir(follow_symlinks=False):
                _tree(entry.path, there, here, copies, moves)
            elif not entry.is_file(follow_symlinks=False):
                continue                    # a socket or a pipe belongs to a process
            elif copies(here):
                shutil.copy2(entry.path, there)
            else:
                try:
                    os.link(entry.path, there)
                except OSError:             # another disk, or a file of somebody else
                    shutil.copy2(entry.path, there)
                    moves.copied = True


def _leads(link: str, moves: Moves) -> str:
    """The text of this link in the copy: the same place there when it leads to a place in the shared folder."""
    text = os.readlink(link)
    full = os.path.normpath(os.path.join(os.path.dirname(link), text))
    for before, now in sorted(moves.pairs, reverse=True, key=lambda p: len(p[0])):
        if inside(full, before):
            return now + full[len(before):] if os.path.isabs(text) or not inside(link, before) else text
    return full


# ── an environment ───────────────────────────────────────────────────────────


def _sites(environment: str) -> list[Path]:
    return [p for p in Path(environment).glob("lib/*/site-packages") if p.is_dir()]


def _pointers(environment: str) -> Iterable[Path]:
    """The files that say where an editable package is."""
    for site in _sites(environment):
        for path in site.iterdir():
            if path.name.endswith((".dist-info", ".egg-info")):
                if (url := path / "direct_url.json").is_file():
                    yield url
            elif _POINTERS.fullmatch(path.name) and path.is_file():
                yield path


def leads_to(environment: str, shared: str) -> bool:
    """Whether a package in this environment is a folder of the shared one."""
    for path in _pointers(environment):
        data = path.read_bytes()
        if os.fsencode(shared) in data:
            return True
        if path.suffix == ".pth" and any(inside(os.path.realpath(os.path.join(path.parent, line.strip())), shared)
                                         for line in os.fsdecode(data).splitlines() if line.strip() and not line.startswith(("import ", "import\t", "#"))):
            return True
    return False


def _point(before: str, now: str, moves: Moves) -> None:
    """Let the scripts and the editable packages of this environment point to the copy, and put the watch in it."""
    for script in (Path(now) / "bin").iterdir():
        if script.is_symlink() or not script.is_file() or script.stat().st_size > MAX_TEXT:
            continue
        data = script.read_bytes()
        if b"\0" not in data:
            _write(script, moves.text(_started_by(data, before, now)), now)
    for path in _pointers(now):
        data = path.read_bytes()
        if path.suffix in (".pth", ".egg-link"):
            old = os.path.join(before, os.path.relpath(path.parent, now))
            lines = os.fsdecode(data).splitlines()
            data = os.fsencode("".join((line if not line.strip() or line.startswith(("import ", "import\t", "#")) else moves.path(line.strip(), old)) + "\n"
                                       for line in lines))
        _write(path, moves.text(data) if path.suffix != ".pth" else data, now)


def _write(path: Path, data: bytes, environment: str) -> None:
    """Write in this environment itself: a link in it (some installers make them) leads to a file that others use too."""
    if not inside(os.path.realpath(path.parent), os.path.realpath(environment)):
        raise RuntimeError(f"{path.parent} is a link that leads out of the environment")
    if path.is_symlink():
        path.unlink()
    path.write_bytes(data)


def _started_by(script: bytes, before: str, now: str) -> bytes:
    """The script with the Python of this environment in its first lines, however that was written down."""
    head, rest = b"".join(script.splitlines(True)[:3]), b"".join(script.splitlines(True)[3:])
    if not head.startswith(b"#!"):
        return script
    found = _INTERPRETER.search(head)
    if not found or os.path.realpath(os.path.dirname(os.fsdecode(found[0]))) != os.path.realpath(os.path.join(before, "bin")):
        return script
    python = os.fsencode(os.path.join(now, "bin", os.path.basename(os.fsdecode(found[0]))))
    if head.startswith(b"#!/bin/sh"):               # the long form: sh starts Python with this file
        return head.replace(found[0], python) + rest
    _, _, after = script.partition(b"\n")
    if len(python) > MAX_SHEBANG or re.search(rb"\s", python):
        return b"#!/bin/sh\n'''exec' \"" + python + b'" "$0" "$@"\n' + b"' '''\n" + after
    return b"#!" + python + b"\n" + after


def watch(environment: str, settings: str) -> None:
    """Python in this environment starts the watch, also without the variables that this check sets."""
    for site in _sites(environment):
        _write(site / "_masons_mark_watch.py", (WATCH / "_masons_mark_watch.py").read_bytes(), environment)
        _write(site / "_masons_mark_watch.json", settings.encode(), environment)
        _write(site / "zzzz_masons_mark_watch.pth", b"import _masons_mark_watch; _masons_mark_watch.begin()\n", environment)


# ── the environments that are not the check's own ────────────────────────────


def remember(environments: Iterable[str]) -> dict[Path, bytes]:
    return {path: path.read_bytes() for e in dict.fromkeys(environments) for path in _pointers(e)}


def led_astray(environments: Iterable[str], known: dict[Path, bytes], folder: str) -> list[str]:
    """Packages of a real environment that the command let point to the copy, which is about to go. What was known is put back."""
    found = []
    for environment in dict.fromkeys(environments):
        for path in _pointers(environment):
            if os.fsencode(folder) in path.read_bytes():
                if path in known:
                    path.write_bytes(known[path])
                found.append(f"{path}" + ("" if path in known else " (new)"))
    return found


def settings(shared: str, copy: str, report: str) -> str:
    return json.dumps({"shared": shared, "copy": copy, "report": report})
