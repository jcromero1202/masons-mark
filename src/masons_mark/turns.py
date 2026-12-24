"""Turn-taking: while one session changes a file through the shell, the others wait.

The line ledger (``masons_mark.ledger``) knows who wrote each line an EDIT TOOL wrote, so
several sessions can share a file. It cannot know that for a shell command. Turns cover that
half, one file at a time: the first open session to change a file through the shell has it
until the change is committed, and the hook refuses the others before they write.

How the writer is found. The disk is compared after every call. A file that changed was
changed by a call that was running and could have written it: one that names the file, or
else one that could write anything. One such session: it is the writer. Several: nobody is
named, each is a possible writer, and one of them settles it with ``masons-mark claim``.

What this never does. It adds refusals to the ledger's own and takes none away, and it
refuses only when it can name another OPEN session. A file with no known writer is treated
as the ledger alone would treat it. An error here is printed and the work goes on.

Turn-taking starts with the first shell PreToolUse event it receives, so it is off for
anyone whose agent settings do not send one, and with MASONS_MARK_TURNS=0.

State: one JSON file per working tree in ``<state>/masons-mark/turns/``. It holds file names,
content hashes, session ids, process ids and times. Of a command that still runs it holds the
words that look like file names; never the rest of its text, and never a file's content.
"""

from __future__ import annotations

import calendar
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import stat as stat_mod
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from . import ledger as L
from . import shell

VERSION = 1
LOCK_WAIT_SECS = 8              # below the hook timeout, so a busy lock never kills the hook
RESERVE_SECS = 300              # how long a file is kept for the session whose turn it became
ASIDE_SECS = 24 * 3600          # how long the record of a stashed or reverted file is kept
CALL_MAX_SECS = 24 * 3600       # a call whose end was never seen stops counting after this
IDLE_SECS = 300                 # a holder that stopped this long ago will not commit by itself
WAIT_SECS = 3600
BIG_FILE = 64 * 1024 * 1024     # above this, size and time stand for the content
SCAN_BYTES = 256 * 1024 * 1024  # one look reads no more than this; size and time stand for the rest
UNREAD = ("stat:", "big:")      # how the print of a file starts whose content was not read
TRANSCRIPT_BYTES = 32 * 1024 * 1024   # nor more than this of all transcripts; the next look goes on from there
TRANSCRIPT_PIECE = 1024 * 1024  # and holds no more than this of one line at a time
START_SLACK_SECS = 2.0          # `ps` rounds start times, and two readings can differ by one
MIN_PREFIX = 6
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "ash", "busybox"})
END_EVENTS = frozenset({"PostToolUse", "PostToolUseFailure"})
State = dict[str, Any]


def is_off(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return L.is_off(env) or (env.get("MASONS_MARK_TURNS") or "").strip() == "0"


# ── state ────────────────────────────────────────────────────────────────────


def _state_path(repo: Path) -> Path:
    return L.state_root(repo) / "turns" / (L._digest(os.path.realpath(repo)) + ".json")


def active(repo: Path) -> bool:
    """Whether a shell PreToolUse event ever reached this working tree."""
    return _state_path(repo).exists()


def _load(path: Path) -> State:
    """The stored state, or a new one: an unreadable or foreign record names nobody."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == VERSION:
            return data
    except (OSError, ValueError):
        pass
    return {"version": VERSION, "fresh": True, "turns": {}, "aside": {}, "calls": {}, "sessions": {},
            "reserved": {}, "waits": {}}


@contextlib.contextmanager
def _locked(repo: Path, wait: float = LOCK_WAIT_SECS) -> Iterator[State]:
    """The state under its lock, saved when the block ends without an error."""
    path = _state_path(repo)
    L.state_dir(repo)
    if path.parent.is_symlink():
        raise RuntimeError(f"{path.parent} is a symlink; refusing to use it")
    path.parent.mkdir(exist_ok=True, mode=0o700)
    with open(path.with_suffix(".lock"), "a+") as lock, L.held():
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError("the turn record is busy") from None
                time.sleep(0.02)
        state = _load(path)
        before = json.dumps(state)
        yield state
        after = json.dumps(state)
        if after != before:   # whoever waits looks again when this file changes
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(after, encoding="utf-8")
            os.replace(tmp, path)


# ── processes ────────────────────────────────────────────────────────────────


class Processes:
    """One look at the process table, through `ps` so that it is the same on Linux and macOS."""

    ROW = re.compile(r"\s*(\d+)\s+(\d+)\s+(\w{3}\s+\w{3}\s+\d+\s+[\d:]+\s+\d{4})\s?(.*)")

    def __init__(self) -> None:
        self.rows: dict[int, tuple[int, str, str]] = {}
        try:
            out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,ppid=,lstart=,args="], capture_output=True,
                                 env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            out = b""
        for line in out.decode("utf-8", "replace").splitlines():
            if m := self.ROW.fullmatch(line):
                self.rows[int(m[1])] = (int(m[2]), m[3], m[4])
        self.known = os.getpid() in self.rows   # False: nothing can be said about any process

    def start(self, pid: int) -> float:
        try:
            return float(calendar.timegm(time.strptime(" ".join(self.rows[pid][1].split()), "%a %b %d %H:%M:%S %Y")))
        except (KeyError, ValueError):
            return 0.0

    def alive(self, proc: list) -> bool:
        """Whether this very process still runs, and not a later one with its number."""
        return proc[0] in self.rows and abs(self.start(proc[0]) - proc[1]) <= START_SLACK_SECS

    def chain(self, pid: int) -> list[int]:
        """`pid` and its ancestors, nearest first, without the first process of the system."""
        out: list[int] = []
        while pid > 1 and pid in self.rows and pid not in out:
            out.append(pid)
            pid = self.rows[pid][0]
        return out

    def is_shell(self, pid: int) -> bool:
        words = self.rows[pid][2].split()
        return bool(words) and words[0].lstrip("-").rsplit("/", 1)[-1] in SHELLS


def _host() -> str:
    """Process numbers mean something only on one machine and in one container."""
    try:
        space = os.readlink("/proc/self/ns/pid")
    except OSError:
        space = ""
    return f"{os.uname().nodename} {space}".strip()


def _bare(text: str) -> str:
    """Without quotes and spacing, which a shell changes on the way to a process."""
    return " ".join(re.sub(r"['\"\\]", "", text).split())


def _left_running(state: State, sid: str, command: str, since: float, procs: Processes) -> list[list]:
    """The processes a call left behind: a background command, or a child it detached.

    One belongs to the call when it started after it, one of the two texts quotes the other,
    and it does not descend from another session's agent. `since` is a start time as `ps` gives
    it, never the clock: on Linux the two can be seconds apart."""
    text = _bare(command)
    mark = _bare(max(command.split("\n"), key=len))[:80]
    agents: dict[int, set[str]] = {}   # one process can be the agent of several sessions
    for other, s in state["sessions"].items():
        if s.get("agent") and s.get("host") == _host():
            agents.setdefault(s["agent"][0], set()).add(other)
    mine = set(procs.chain(os.getpid()))
    found = []
    for pid, (_, _, args) in procs.rows.items():
        shown = _bare(args)
        if pid in mine or not ((len(mark) > 3 and mark in shown) or (" " in shown and shown in text)):
            continue
        if procs.start(pid) < since - START_SLACK_SECS:
            continue
        if sid in next((agents[p] for p in procs.chain(pid) if p in agents), {sid}):
            found.append([pid, procs.start(pid)])
    return found


# ── sessions ─────────────────────────────────────────────────────────────────


def _seen(state: State, sid: str, procs: Processes) -> State:
    """Note that this session made a call now, and learn which process its agent is.

    Every hook runs below the agent. The nearest process that is above two hooks in a row and
    is not a shell is the agent; until there have been two, or without `ps`, only the time of
    the last call says whether the session is open."""
    session = state["sessions"].setdefault(sid, {})
    session.update(seen=time.time(), ended=False, idle=0)
    if not procs.known:
        return session
    if session.get("host") != _host():
        session.update(host=_host(), above=[], agent=None)
    above = [[p, procs.start(p)] for p in procs.chain(os.getpid())[1:]]
    here = {p for p, _ in above}
    agent = session.get("agent")
    if agent and not (agent[0] in here and procs.alive(agent)):
        session.update(agent=None)   # resumed in another process: learn it again from here on
    elif not agent:
        session["agent"] = next((p for p in session.get("above") or [] if p[0] in here and procs.alive(p)
                                 and not procs.is_shell(p[0])), None)
    session["above"] = above
    return session


def _open(state: State, procs: Processes) -> set[str]:
    """Sessions that may still be working: a call within the liveness window, no SessionEnd,
    and an agent process that is not known to be gone."""
    now, ttl, host = time.time(), L.live_ttl(), _host()
    out = set()
    for sid, s in state["sessions"].items():
        gone = (procs.known and s.get("agent") and s.get("host") == host and not procs.alive(s["agent"]))
        if not s.get("ended") and now - s.get("seen", 0) <= ttl and not gone:
            out.add(sid)
    return out


# ── the disk ─────────────────────────────────────────────────────────────────


def _dirty(repo: Path) -> list[str]:
    """Files whose content on disk differs from HEAD, and untracked ones."""
    env = {**L.shared_index_env(repo), "GIT_OPTIONAL_LOCKS": "0"}
    changed = L._ok(L._git(repo, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff",
                           "--ignore-submodules=all", L.base_rev(repo), "--", env=env), "diff")
    new = L._ok(L._git(repo, "ls-files", "-z", "--others", "--exclude-standard", env=env), "ls-files")
    return sorted({p for p in L._nul(changed.stdout) + L._nul(new.stdout) if not p.endswith("/")})


def _stat(full: Path) -> list[int]:
    try:
        st = full.lstat()
        return [st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino]
    except OSError:
        return []


def _content(full: Path) -> str:
    """A hash of what the file is now: its bytes and executable bit, a link's target, or absence."""
    try:
        st = full.lstat()
        if stat_mod.S_ISLNK(st.st_mode):
            return "link:" + hashlib.sha1(os.readlink(full).encode("utf-8", "surrogateescape")).hexdigest()
        if not stat_mod.S_ISREG(st.st_mode):
            return "other"
        if st.st_size > BIG_FILE:
            return f"big:{st.st_size}:{st.st_mtime_ns}"
        return hashlib.sha1(full.read_bytes()).hexdigest() + ("x" if st.st_mode & 0o100 else "")
    except OSError:
        return "missing"


def _editors(repo: Path, rel: str) -> set[str]:
    """Sessions that hold lines of `rel` in the line ledger."""
    lines = L._record(repo, rel).get("lines") or {}
    return {s for owners in lines.values() for o in owners
            for s in (L._participants(o) if o.startswith(L.CONTESTED) else {o} if L._is_session(o) else ())}


# ── who wrote what ───────────────────────────────────────────────────────────


def _answered(call: State, budget: list[int]) -> bool:
    """Whether the session's own transcript has this call's result. A call another hook refuses,
    or that is interrupted, gets a result but no further hook event; a call waiting for an
    approval has neither. Looks only for the call's id, only in what was added since, and
    reads no more than `budget[0]` bytes, which it lowers: all calls of one look share it."""
    if not call.get("id") or not call.get("log"):
        return False
    mark = call["id"].encode()
    overlap = len(mark) + 32   # what is looked for may be cut in two by the end of a piece
    try:
        with open(call["log"], "rb") as log:
            while budget[0] > overlap:
                size = min(TRANSCRIPT_PIECE, budget[0])
                log.seek(call["from"])
                piece = log.readline(size)
                budget[0] -= len(piece)
                named, result = call.get("line") or (False, False)
                named, result = named or mark in piece, result or b'"tool_result"' in piece or b'_output"' in piece
                if piece.endswith(b"\n"):
                    call.update({"from": call["from"] + len(piece), "line": None})
                    if named and result:
                        return True
                elif len(piece) == size > overlap:   # a part of a long line
                    call.update({"from": call["from"] + size - overlap, "line": [named, result]})
                else:
                    break   # still being written
    except OSError:
        pass
    return False


def _writers(state: State, rel: str, opened: set[str]) -> tuple[set[str], bool, bool]:
    """(the sessions whose calls may have written `rel`, whether somebody unseen may have,
    whether it was an edit tool)."""
    calls = [c for c in state["calls"].values() if c["sid"] in opened]
    naming = [c for c in calls if any(shell.covers(n, rel) for n in (*c["names"], *c["hints"]))]
    if naming:
        return {c["sid"] for c in naming}, False, all(c["edit"] for c in naming)
    able = {c["sid"] for c in calls if not c["returned"] and c["level"] == shell.ANYTHING}
    # A command left running (a development server, a watcher) is not named for a file it does not
    # name: it would be a possible writer of everything. It does stop anyone else being named alone.
    unseen = any(c["returned"] and c["level"] == shell.ANYTHING and c["sid"] not in able for c in calls)
    unseen = unseen or any(state["sessions"][s].get("unwired") and s not in able for s in opened)
    return able, unseen, False


def _scan(repo: Path, state: State, procs: Processes, only: Iterable[str] = ()) -> list[str]:
    """Bring the turns up to date with the disk; return the files that changed since the last look.
    `only`: the files an edit tool just wrote. Nothing else is looked at then, and no call is
    retired: what else changed belongs to a shell call, and the next look finds it."""
    now, turns, calls = time.time(), state["turns"], state["calls"]
    opened = _open(state, procs)
    present, wanted, budget = set(), set(only), [TRANSCRIPT_BYTES]
    for call in calls.values():
        if not wanted and not call["returned"] and _answered(call, budget):
            call.update(returned=True, left=[])
    # Which leftovers still run is read BEFORE the disk, and they are dropped after it: what one
    # wrote just before it ended is still laid to its call.
    over = [k for k, c in calls.items() if now - c["at"] > CALL_MAX_SECS or c["sid"] not in state["sessions"]
            or (c["returned"] and not any(procs.alive(p) for p in c["left"]))] if not wanted else []
    dirty, files, size = _dirty(repo), 0, 0

    def read(rel: str, sig: list[int]) -> str:
        """The file's print, or "" when this look has read enough."""
        nonlocal files, size
        cost = sig[2] if sig and sig[2] <= BIG_FILE else 0
        if files >= L.DIRTY_SCAN_CAP or size + cost > SCAN_BYTES:
            return ""
        files, size = files + 1, size + cost
        return _content(repo / rel)

    present.update(dirty)
    for rel in [r for r in turns if r not in present and (not wanted or r in wanted)]:
        turn, sig = turns.pop(rel), _stat(repo / rel)
        if turn["stat"] == sig:
            continue   # committed as it was
        if turn["print"].startswith(UNREAD) or read(rel, sig) != turn["print"]:
            state["aside"][rel] = {**turn, "until": now + ASIDE_SECS}   # reverted or stashed, not committed
    state["aside"] = {r: t for r, t in state["aside"].items() if t["until"] > now}
    fresh, moved = state.pop("fresh", False), []
    for rel in dirty:
        if wanted and rel not in wanted:
            continue
        turn, sig = turns.get(rel), _stat(repo / rel)
        if turn and turn["stat"] == sig:
            continue
        # A file once known by its size and time only stays so: its content then was never read.
        seen = "" if turn and turn["print"].startswith("stat:") else read(rel, sig)
        seen = seen or f"stat:{sig}"
        if turn and turn["print"] == seen:
            turn["stat"] = sig
            continue
        back = state["aside"].get(rel) if not turn else None
        unread = back and (back["print"].startswith(UNREAD) or seen.startswith(UNREAD))
        if back and (unread or back["print"] == seen):   # it came back, or that cannot be told
            old = {*back["shell"], *back["doubt"]}
            able, _, _ = _writers(state, rel, opened)
            turn = turns[rel] = {"shell": back["shell"], "doubt": back["doubt"], "print": seen, "stat": sig}
            del state["aside"][rel]
            if unread or able - old:   # another session brought it back, or wrote the same thing again
                turn.update(shell={}, doubt=sorted(old | able))
                moved.append(rel)
            continue
        turn = turns.setdefault(rel, {"shell": {}, "doubt": []})
        turn.update(print=seen, stat=sig)
        moved.append(rel)
        if wanted:
            continue
        able, unseen, by_edit = _writers(state, rel, opened) if not fresh else (set(), True, False)
        if by_edit and len(able) == 1:
            continue   # the ledger has its lines
        others = ({*turn["shell"], *_editors(repo, rel)} & opened) - able
        if len(able) == 1 and not unseen and not others:
            turn["shell"].setdefault(*able, now)
        else:   # nobody, several, or somebody inside another session's file
            turn["doubt"] = sorted({*turn["doubt"], *able, *([L.UNKNOWN] if unseen or not able else [])})
    for key in over:
        calls.pop(key, None)
    oldest = now - max(L.live_ttl(), ASIDE_SECS)
    state["sessions"] = {s: v for s, v in state["sessions"].items() if v.get("seen", 0) > oldest}
    state["reserved"] = {r: v for r, v in state["reserved"].items()
                         if v["until"] > now and v["sid"] in opened and r not in moved}
    state["waits"] = {p: w for p, w in state["waits"].items()
                      if w["sid"] in opened and (not procs.known or procs.alive([int(p), w["start"]]))}
    return moved


def _blockers(repo: Path, state: State, rel: str, me: str, by_shell: bool, opened: set[str]) -> list[str]:
    """Open sessions this one has to wait for before it writes `rel` that way."""
    turn = state["turns"].get(rel) or {"shell": {}, "doubt": []}
    holding = {*turn["shell"], *turn["doubt"]}
    if by_shell and rel in state["turns"]:
        holding |= _editors(repo, rel)
    if rel in state["reserved"]:
        holding.add(state["reserved"][rel]["sid"])
    return sorted((holding & opened) - {me})


# ── what is said ─────────────────────────────────────────────────────────────


def _names(sids: Iterable[str]) -> str:
    return ", ".join(L.session_label(s) for s in sids)


def _wrote(line: str, repo: Path, state: State, rel: str, sids: Iterable[str]) -> str:
    """The line itself. If it names the one session known to have written this file, `words` may add what it said."""
    sids = list(sids)
    if len(sids) == 1 and sids[0] in state["turns"].get(rel, {"shell": {}})["shell"]:
        L.WROTE[line] = sids[0], str(repo / rel)
    return line


def _quoted(paths: Iterable[str]) -> str:
    return " ".join(shlex.quote(p) for p in paths)


def _unsettled(state: State, paths: Iterable[str], me: str) -> str:
    """What to do about files this session may have written itself: waiting would not end."""
    rows = [(p, [s for s in state["turns"][p]["doubt"] if s not in (me, L.UNKNOWN)]) for p in paths
            if me in state["turns"].get(p, {}).get("doubt", ())]
    if not rows:
        return ""
    names = _quoted(p for p, _ in rows)
    return ("\n".join(f"{p}: it is not known who made the last change, you or {_names(who) or 'something else'}."
                      for p, who in rows)
            + f"\nDo not wait for this. Read `git diff HEAD -- {names}`. If every line there that is not "
              f"recorded as another session's is yours: {L.COMMAND} claim {L.as_arguments([p for p, _ in rows])}")


def _refusal(repo: Path, state: State, hit: dict[str, list[str]], me: str) -> str:
    some = list(hit)[:6]
    unsettled = _unsettled(state, some, me)
    held = [r for r in some if me not in state["turns"].get(r, {}).get("doubt", ())]
    rows = []
    for rel in held:
        turn = state["turns"].get(rel) or {"shell": {}, "doubt": []}
        by_edit_only = not (set(hit[rel]) & {*turn["shell"], *turn["doubt"]}) and rel not in state["reserved"]
        rows.append(_wrote(f"{rel} is being changed by {_names(hit[rel])}"
                    + (" with the edit tool. Use the edit tool on it too, now: then your lines are kept apart."
                       if by_edit_only else "."), repo, state, rel, hit[rel]))
    more = f"\n(+{len(hit) - len(some)} more file(s))" if len(hit) > len(some) else ""
    text = "masons-mark: nothing was run, and nothing was changed.\n" + "\n".join([*rows, *([unsettled] if unsettled else [])]) + more
    if held:
        names, who = L.as_arguments(held), sorted({s for r in held for s in hit[r]})
        text += (f"\nFirst come, first served. Choose one:\n"
                 f"  - Do other work, and be told when it is your turn. Run this in the BACKGROUND; it ends then:\n"
                 f"      {L.COMMAND} wait {names}\n"
                 f"  - Need the file now? Ask that session to commit it, or to run `{L.COMMAND} claim {names}`:\n"
                 f"    then both of you can change it with the edit tool.\n"
                 f"  - Is that session gone for good? Take its change over: {L.COMMAND} claim --from {who[0][:8]} {names}\n"
                 f"Do not write the file another way: the change is found afterwards, and it stops both commits.")
    return text


# ── agent hooks ──────────────────────────────────────────────────────────────


def _transcript(payload: dict) -> tuple[str, int]:
    """The file this call's result will be written to, and its size now."""
    path = Path(str(payload.get("transcript_path") or ""))
    if agent := payload.get("agent_id"):
        path = path.with_suffix("") / "subagents" / f"agent-{agent}.jsonl"
    try:
        return str(path), path.stat().st_size if path.is_file() else 0
    except OSError:
        return "", 0


def _new_call(payload: dict, me: str, level: int, names: Iterable[str], hints: Iterable[str], edit: bool) -> State:
    log, size = _transcript(payload)
    return {"sid": me, "at": time.time(), "edit": edit, "level": level, "names": sorted(names),
            "hints": sorted(hints), "returned": False, "left": [], "agent": bool(payload.get("agent_id")),
            "id": str(payload.get("tool_use_id") or ""), "log": log, "from": size}


def _targets(payload: dict, given: dict) -> dict[Path, list[str]]:
    """The files an edit tool call names, by repository."""
    cwd, found = str(payload.get("cwd") or os.getcwd()), {}
    for raw in L.edited_paths(given):
        repo = L.repo_of(Path(os.path.join(cwd, raw)))
        if repo is not None and (rel := shell.relative(raw, cwd, str(repo))):
            found.setdefault(repo, []).append(rel)
    return found


def still_here(payload: dict) -> None:
    """Tell the ledger that this session is alive, as its own hook does for a call that goes ahead."""
    given = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    cwd = str(payload.get("cwd") or os.getcwd())
    paths = [os.path.join(cwd, p) for p in L.edited_paths(given)] if payload.get("tool_name") in L.EDIT_TOOLS else []
    for repo in {L.repo_of(Path(p)) for p in paths or [str(given.get("workdir") or cwd)]} - {None}:
        L.touch_live(repo, L.current_session(os.environ, str(payload.get("session_id") or "")))


def hook(payload: dict, env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """One agent hook event. Returns (why the call must not run, what to tell the session)."""
    env = os.environ if env is None else env
    me = L.current_session(env, str(payload.get("session_id") or ""))
    if not me or is_off(env):
        return "", ""
    event, tool = payload.get("hook_event_name") or "", payload.get("tool_name") or ""
    given = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    cwd = str(payload.get("cwd") or os.getcwd())
    if event in ("Stop", "SessionEnd"):
        repo = L.repo_of(Path(cwd))
        if repo is not None and active(repo):
            _pause(repo, me, ended=event == "SessionEnd")
        return "", ""
    if event != "PreToolUse" and event not in END_EVENTS:
        return "", ""
    if tool in L.SHELL_TOOLS:
        return _shell_event(payload, me, event, str(given.get("command") or ""), str(given.get("workdir") or cwd))
    if tool not in L.EDIT_TOOLS:
        return "", ""
    refusals, notes = [], []
    for repo, rels in _targets(payload, given).items():
        if active(repo):
            call = _new_call(payload, me, shell.NAMED, rels, (), edit=True)
            key = L._digest(me, call["id"], *rels)
            if event == "PreToolUse":
                refusals.append(_before(repo, me, key, call))
            else:
                notes.append(_after(repo, me, key, call))
    return "\n".join(filter(None, refusals)), "\n".join(filter(None, notes))


def _shell_event(payload: dict, me: str, event: str, command: str, cwd: str) -> tuple[str, str]:
    """A shell call counts in the repository it starts in, and in the one it first changes to."""
    refusals, notes = [], []
    for repo in dict.fromkeys(L.repo_of(Path(p)) for p in (cwd, shell.start_dir(command, cwd))):
        if repo is None or (event != "PreToolUse" and not active(repo)):
            continue
        reach = shell.reach(command, cwd, str(repo))
        call = _new_call(payload, me, reach.level, reach.names, reach.hints, edit=False)
        key = L._digest(me, call["id"] or command)
        if event == "PreToolUse":
            refusals.append(_before(repo, me, key, call, whole_tree=reach.whole_tree))
        else:
            notes.append(_after(repo, me, key, call, command))
    return "\n".join(filter(None, refusals)), "\n".join(filter(None, notes))


def _pause(repo: Path, me: str, *, ended: bool) -> None:
    """The session finished its reply, or closed: its calls are over. What it left running is not."""
    procs = Processes()
    with _locked(repo) as state:
        if me not in state["sessions"]:
            return
        _scan(repo, state, procs)
        state["calls"] = {k: c for k, c in state["calls"].items()
                          if c["sid"] != me or (not ended and (c["returned"] or c["agent"]))}
        state["sessions"][me].update(ended=ended, idle=time.time())


def _before(repo: Path, me: str, key: str, call: State, *, whole_tree: bool = False) -> str:
    procs = Processes()
    with _locked(repo) as state:
        session = _seen(state, me, procs)
        if not call["edit"]:
            session["unwired"] = False
        _scan(repo, state, procs)
        opened = _open(state, procs)
        known = sorted({*state["turns"], *state["reserved"]})
        rels = call["names"] if call["edit"] else [r for r in known if any(shell.covers(n, r) for n in call["names"])]
        hit = {r: who for r in rels if (who := _blockers(repo, state, r, me, not call["edit"], opened))}
        if whole_tree and not hit:
            hit = {r: who for r in known if (who := _blockers(repo, state, r, me, True, opened))}
        if hit:
            return _refusal(repo, state, hit, me)
        state["calls"][key] = {**call, "began": procs.start(os.getpid())}
    return ""


def _after(repo: Path, me: str, key: str, call: State, command: str = "") -> str:
    procs, notes = Processes(), []
    with _locked(repo) as state:
        session = _seen(state, me, procs)
        if key in state["calls"]:
            call = state["calls"][key]
        else:   # its start was never seen: this session's settings do not send it, or that hook failed
            state["calls"][key] = call = {**call, "began": procs.start(os.getpid())}
            session["unwired"] = session.get("unwired", False) or not call["edit"]
        moved = _scan(repo, state, procs, only=call["names"] if call["edit"] else ())
        left = [] if call["edit"] or call["level"] == shell.READS else \
            _left_running(state, me, command, call["began"], procs)
        if left:
            state["calls"][key] = {**call, "returned": True, "left": left}
        else:
            state["calls"].pop(key, None)
        opened = _open(state, procs)
        for rel in moved:
            turn = state["turns"][rel]
            others = sorted(({*turn["shell"], *turn["doubt"], *_editors(repo, rel)} & opened) - {me})
            if me in turn["doubt"] and others:
                notes.append(f"{rel} changed while this command and {_names(others)} could both have written it.")
        if notes:
            notes.append("Neither session can commit these files until that is settled. If the change is yours: "
                         f"{L.COMMAND} claim <path>. If you wrote into another session's file by accident, undo "
                         "your part and tell that session.")
        for wait in state["waits"].values():
            held = [p for p in wait["paths"] if me in _blockers(repo, state, p, wait["sid"], wait["alone"], opened)]
            if wait["sid"] != me and held and me not in wait["told"]:
                wait["told"].append(me)
                notes.append(f"{L.session_label(wait['sid'])} is waiting for {', '.join(held)}. Commit as soon as your "
                             f"piece is complete, or run `{L.COMMAND} claim {L.as_arguments(held)}` so that both of you can "
                             "change it with the edit tool.")
    return "\n".join(notes)


# ── commit ───────────────────────────────────────────────────────────────────


def commit_check(repo: Path, paths: Iterable[str], me: str, claims: Iterable[str],
                 env: Mapping[str, str]) -> tuple[list[str], list[str]]:
    """(why these files cannot be committed by `me` now, what is worth knowing). Refuses only for
    a file that another open session wrote, or may have written, through the shell."""
    if is_off(env) or not active(repo):
        return [], []
    adopt, claimed, procs = L.adopt_list(env), [os.path.normpath(c) for c in claims], Processes()
    refused, notes = [], []
    with _locked(repo) as state:
        _scan(repo, state, procs)
        opened = _open(state, procs)
        for rel in paths:
            turn = state["turns"].get(rel)
            if not turn:
                continue
            wrote = [s for s in turn["shell"] if s != me and not L._adopted(s, adopt)]
            maybe = [s for s in turn["doubt"] if s not in (me, L.UNKNOWN, *wrote) and not L._adopted(s, adopt)]
            if any(shell.covers(c, rel) for c in claimed):
                maybe = []
            if now := [s for s in wrote if s in opened]:
                refused.append(_wrote(f"  {rel}: changed through the shell by {_names(now)}", repo, state, rel, now))
            elif now := [s for s in maybe if s in opened]:
                refused.append(f"  {rel}: it is not known who wrote part of it (possible: {_names(now)})")
            elif opened - {me} and (wrote or L.UNKNOWN in turn["doubt"]):
                notes.append(f"{rel} holds a change " + (f"made by {_names(wrote)}, which has ended"
                                                         if wrote else "whose writer is not known"))
    return refused, notes


def explain_commit(refused: list[str]) -> str:
    return ("this commit may hold another open session's work:\n" + "\n".join(refused) + "\n"
            "  Leave those files out, or let that session commit them first.\n"
            "  Every line in `git diff HEAD -- <path>` is yours after all: " + L.COMMAND + " claim <path> records that.\n"
            "  Taking over that session's work on purpose: MASONS_MARK_ADOPT=<id-prefix>.")


def guard_staged(repo: Path, me: str, env: Mapping[str, str] | None = None) -> int:
    """pre-commit, after the ledger's own guard: the same check for a plain `git commit`."""
    env = dict(os.environ if env is None else env)
    if not me or is_off(env) or not active(repo):
        return 0
    names = L._ok(L._git(repo, "diff", "--cached", "--name-only", "-z", "--no-renames",
                         L.head_sha(repo, env=env) or L.EMPTY_TREE, env=env), "diff --cached")
    refused, _ = commit_check(repo, L._nul(names.stdout), me, L.claims_from_env(env), env)
    if not refused:
        return 0
    print("masons-mark: " + explain_commit(refused), file=sys.stderr)
    if (env.get("MASONS_MARK_ENFORCE") or "1").strip() == "0":
        print("  (MASONS_MARK_ENFORCE=0: reporting only, commit allowed.)", file=sys.stderr)
        return 0
    return L.EXIT_REFUSED


# ── commands ─────────────────────────────────────────────────────────────────


def claim(repo: Path, rel: str, me: str, source: str = "") -> tuple[str, tuple[int, int], bool]:
    """Record the shell changes in `rel` as this session's. Returns (why it is not this session's
    turn, the added and removed lines the ledger moved, whether an open question about the writer was settled).

    The ledger records the claim in every case, exactly as without turns: a turn that names the
    wrong session must not cost this one its lines. The turn of another open session stands.

    Afterwards the ledger knows every line, so other sessions can use the edit tool on the file.
    `source`: the id prefix of a session whose change is taken over on purpose."""
    if is_off():
        return "", L.claim(repo, rel, me), False
    moved, tried, settled = None, False, False
    try:
        if not active(repo):
            tried = True
            return "", L.claim(repo, rel, me), False
        procs = Processes()
        with _locked(repo) as state:
            _scan(repo, state, procs)
            turn = state["turns"].get(rel) or {"shell": {}, "doubt": []}
            others = [s for s in turn["shell"] if s != me and not _is_named(s, source)]
            now = sorted(set(others) & _open(state, procs))
            tried = True
            moved = L.claim(repo, rel, me)
            if now:
                found = (f"Your claim of {sum(moved)} line(s) is recorded, so neither of you can commit the file now."
                         if any(moved) else "Your claim found no line without an owner and changed nothing.")
                return (f"{rel} was changed through the shell by {_names(now)}, which is still open and keeps its turn. {found} "
                        f"Agree with that session. If the change is yours: {L.COMMAND} claim --from {now[0][:8]} {L.as_arguments([rel])}. "
                        f"If it is not, that session can commit lines you claimed with MASONS_MARK_ADOPT={me[:8]}"), moved, False
            settled = bool(turn["shell"] or turn["doubt"])
            turn.update(shell={}, doubt=[])
            state["reserved"].pop(rel, None)
            return "", moved, settled
    except Exception as exc:  # noqa: BLE001 - the ledger's own claim does not depend on turns
        if tried and moved is None:
            raise   # the ledger's error, not one of turns
        print(f"masons-mark claim: turn-taking skipped after internal error {type(exc).__name__}: {exc}", file=sys.stderr)
    return "", L.claim(repo, rel, me) if moved is None else moved, settled


def _is_named(sid: str, source: str) -> bool:
    """Whether `--from <source>` means this session: its whole id, or enough of its start."""
    return sid == source or (len(source) >= MIN_PREFIX and sid.startswith(source))


def _circle(repo: Path, state: State, me: str, paths: Iterable[str], alone: bool, opened: set[str]) -> list[str]:
    """The sessions that already wait, directly or not, for a file `me` holds, if `me` waited too."""
    todo, seen = {b for p in paths for b in _blockers(repo, state, p, me, alone, opened)}, set()
    while todo:
        sid = todo.pop()
        if sid == me:
            return sorted(seen)
        if sid not in seen:
            seen.add(sid)
            todo |= {b for w in state["waits"].values() if w["sid"] == sid
                     for p in w["paths"] for b in _blockers(repo, state, p, sid, w["alone"], opened)}
    return []


def wait(repo: Path, paths: list[str], me: str, *, alone: bool = False, limit: float = WAIT_SECS,
         step: float = 1.0) -> tuple[int, str]:
    """Return when it is this session's turn: 0 its turn, 3 it has to act itself, 4 gave up."""
    if is_off() or not active(repo):
        return 0, "Turn-taking is not in use in this working tree; there is nothing to wait for."
    pid, began, end, looked = str(os.getpid()), time.time(), time.monotonic() + limit, None
    try:
        while True:
            left = end - time.monotonic()
            # Cheap signs that something may have changed, and a look every so often without any.
            signs = [*(_stat(repo / p) for p in paths), _stat(_state_path(repo)), int(left // 15), left <= 0]
            if signs != looked:
                try:
                    if (answer := _look(repo, paths, me, alone, pid, began, end - limit, end)) is not None:
                        return answer
                    looked = [*signs[:-3], _stat(_state_path(repo)), *signs[-2:]]
                except TimeoutError:   # busy: look again at the next step
                    if end <= time.monotonic():
                        return 4, (f"The turn record stayed busy, so it is not known whose turn {', '.join(paths)} is. "
                                   "Wait again.")
            time.sleep(max(0.0, min(step, end - time.monotonic())))
    finally:
        with contextlib.suppress(Exception), _locked(repo, min(step, 1)) as state:
            state["waits"].pop(pid, None)


def _look(repo: Path, paths: list[str], me: str, alone: bool, pid: str, began: float,
          since: float, end: float) -> tuple[int, str] | None:
    """One look for `wait`, which began at `began`. `since` and `end` are the same start and its
    limit as `time.monotonic` gives them: how long this waits never depends on the wall clock."""
    procs = Processes()
    with _locked(repo, min(LOCK_WAIT_SECS, max(end - time.monotonic(), 0.5))) as state:
        if (mine := state["sessions"].get(me)) and time.time() - mine["seen"] > 60:
            mine["seen"] = time.time()   # a session that waits is not gone
        _scan(repo, state, procs)
        opened = _open(state, procs) | {me}
        if text := _unsettled(state, paths, me):
            return 3, text
        if ring := _circle(repo, state, me, paths, alone, opened):
            return 3, (f"Waiting would never end: {_names(ring)} already waits for a file you hold. Move first: "
                       f"commit what is complete, or run `{L.COMMAND} claim <your file>`, then wait again.")
        state["waits"].setdefault(pid, {"sid": me, "paths": paths, "alone": alone, "at": began,
                                        "start": procs.start(int(pid)), "told": []})
        held = {p: who for p in paths if (who := _blockers(repo, state, p, me, alone, opened))}
        ahead = [w for p, w in state["waits"].items() if p != pid and w["sid"] != me and w["at"] < began
                 and set(w["paths"]) & set(paths)]
        if not held and not ahead:
            if shared := [p for p in paths if _blockers(repo, state, p, me, True, opened)]:
                return 0, (f"You can change {', '.join(shared)} now, with the edit tool only: another session has "
                           "lines in it. Read it again first. For the shell, wait again with --alone.")
            for rel in paths:
                state["reserved"][rel] = {"sid": me, "until": time.time() + RESERVE_SECS}
            return 0, (f"Your turn: {', '.join(paths)}. Read it again first, it may have changed. "
                       f"Kept for you for {RESERVE_SECS // 60} minutes.")
        holders = sorted({s for who in held.values() for s in who})
        stopped = [s for s in holders if (idle := state["sessions"][s].get("idle"))
                   and min(time.time() - idle, time.monotonic() - since) > IDLE_SECS]
        if stopped or time.monotonic() >= end:
            who = _names(stopped or holders or sorted({w["sid"] for w in ahead}))
            return 4, (f"{who} {'has stopped working without committing' if stopped else 'still has'} "
                       f"{', '.join(held or paths)}. Ask it to commit, or to run `{L.COMMAND} claim`, then wait again.")
    return None


def status(repo: Path, me: str) -> str:
    """The files with a turn, for `masons-mark status`. Reads the last record; writes nothing."""
    if is_off() or not active(repo):
        return ""
    state, procs = _load(_state_path(repo)), Processes()
    opened, rows, dirty = _open(state, procs), [], set(_dirty(repo))

    def who(sids: Iterable[str]) -> str:
        return ", ".join(("you" if s == me else L.session_label(s)) + ("" if s in opened or s == me else " (ended)")
                         for s in sids)

    for rel, turn in sorted(state["turns"].items()):
        maybe = [s for s in turn["doubt"] if s != L.UNKNOWN]
        if rel in dirty and (turn["shell"] or maybe):
            rows.append(_wrote(f"- {rel}: " + "; ".join(filter(None, [
                f"changed through the shell by {who(turn['shell'])}" if turn["shell"] else "",
                f"not known who wrote part of it (possible: {who(maybe)})" if maybe else ""])), repo, state, rel, {*turn["shell"]} - {me}))
    rows += [f"- {rel}: kept for {who([r['sid']])}" for rel, r in sorted(state["reserved"].items()) if r["until"] > time.time()]
    rows += [f"- {who([w['sid']])} waits for {', '.join(w['paths'])}" for p, w in state["waits"].items()
             if not procs.known or procs.alive([int(p), w["start"]])]
    return "File turns (one session at a time changes a file through the shell):\n" + "\n".join(rows) if rows else ""
