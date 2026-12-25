"""Who a session is, and what it said it was doing. Runs in a process of its own, for `masons_mark.words`.

Reads, and writes nothing: the names Claude Code keeps of its open sessions, and the session's own log,
which has every command with the description the agent gave it and the time it ran. Whoever asks waits
two seconds at most (six for "running") and then does without, so a folder that hangs, a log that is damaged or a format
that changes costs a few words of a message and nothing else.

Question, on stdin: {"sessions": [id], "changes": [[id, file]]}. Answer, one JSON line each as soon as it is
known: {"session": id, "agent": "Claude Code", "name": "..."} and {"change": n, "said": "..."}.
Or {"open": true}: every session of Claude Code that is open, with its name and whether that is "derived" (made up).
Or {"where": true}: every such session, with its folder "cwd", its process "pid" and when that "started".
Or {"running": [id]}: {"session": id, "running": [{"why", "from", "behind", "sub"}]}, the shell commands that have not ended, or null
if that is not known. "behind": Claude Code confirmed that it runs in the background.
"""

from __future__ import annotations

import functools
import glob
import itertools
import json
import math
import os
import re
import stat
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

NAME_BYTES = 64 * 1024
NAME_FILES = 1000
TEXT = 1000                     # characters of a name or a description that are passed on
LOG_BYTES = 512 * 1024 * 1024   # of a longer log nothing is used: half a log cannot say what else was running. 85 MB took half a second
NOTICE = re.compile(r"\s*<task-notification>\s*<task-id>[\w-]+</task-id>\s*<tool-use-id>([\w-]+)</tool-use-id>\s*"
                    r"(?:<output-file>[^<]*</output-file>\s*)?<status>(?:completed|failed|killed|stopped)</status>")


def records(home: Path) -> dict[str, dict]:
    """session -> what Claude Code wrote down about it last."""
    found: dict[str, tuple[float, dict]] = {}
    try:
        with os.scandir(home / ".claude" / "sessions") as folder:
            entries = [e for e in itertools.islice(folder, NAME_FILES) if e.name.endswith(".json")]
    except OSError:
        return {}
    for entry in entries:
        try:
            info = entry.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > NAME_BYTES:
                continue
            data = json.loads(Path(entry.path).read_bytes())
            if isinstance(data.get("name"), str) and info.st_mtime > found.get(data["sessionId"], (0.0, {}))[0]:
                found[data["sessionId"]] = info.st_mtime, data
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
    return {sid: data for sid, (_, data) in found.items()}


def is_running(pid: object) -> bool:
    try:
        os.kill(int(str(pid)), 0)
    except PermissionError:
        return True
    except (OSError, ValueError, OverflowError):
        return False
    return True


def logs(home: Path, sid: str) -> list[Path]:
    """The log of a Claude Code session, and those of its subagents."""
    projects, sid = home / ".claude" / "projects", glob.escape(sid)
    return [*projects.glob(f"*/{sid}.jsonl"), *projects.glob(f"*/{sid}/subagents/*.jsonl")]


def is_codex(home: Path, sid: str) -> bool:
    return next((home / ".codex" / "sessions").glob(f"*/*/*/rollout-*{glob.escape(sid)}*.jsonl"), None) is not None


def notice(entry: dict) -> str:
    """The call in the background that is over according to this entry. Claude Code itself writes such a notice in three
    places; the same text anywhere else, for example in a file somebody read, says nothing."""
    if entry.get("type") == "queue-operation":
        text = entry.get("content") if entry.get("operation") == "enqueue" else None
    elif entry.get("type") == "attachment":
        text = entry["attachment"].get("prompt") if entry["attachment"].get("commandMode") == "task-notification" else None
    else:
        origin = entry.get("origin")
        text = entry["message"]["content"] if isinstance(origin, dict) and origin.get("kind") == "task-notification" else None
    match = NOTICE.match(text) if isinstance(text, str) else None
    return match[1] if match else ""


def calls(log: Path, damaged: list[float] | None = None) -> list[dict]:
    """The tool calls in this log: from when to when each ran, and for a shell command what it was for. One whose end
    is not in the log counts as running ever since.
    A call that starts a subagent is left out; what that does is in a log of its own.
    `damaged` gets, for lines that cannot be read, the latest time they can be from: that of the next line, or of the whole
    log. A last line that is still being written is one of them.
    OSError if the log is longer than LOG_BYTES, also when it grows past that while it is read."""
    most, gap = LOG_BYTES, False
    found: dict[str, dict] = {}
    tasks: dict[str, dict] = {}     # the calls in the background, by the id Claude Code gave them

    def over(call: dict | None, at: float) -> None:
        if call and not call["twice"]:
            call["to"] = min(call["to"], at)

    with log.open("rb") as file:
        while line := file.readline(most + 1):
            most -= len(line)
            if most < 0:
                raise OSError("the log is too long")
            gap = gap or not line.endswith(b"\n")
            if b'"tool_use"' not in line and b'"tool_result"' not in line and b"<task-notification>" not in line:
                continue
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                gap = True
                continue
            try:
                at = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).timestamp()
                if gap and damaged is not None:
                    damaged.append(at)
                gap = False
                over(found.get(notice(entry)), at)
                if entry.get("type") not in ("assistant", "user"):
                    continue
                for part in entry["message"]["content"]:
                    if part["type"] == "tool_use" and part["name"] not in ("Agent", "Task"):
                        given = part["input"]
                        if part["id"] in found:     # two calls with one id: neither explains anything
                            found[part["id"]].update(to=math.inf, why=None, twice=True)
                        else:
                            shell = part["name"] == "Bash"
                            found[part["id"]] = {"from": at, "to": math.inf, "shell": shell, "twice": False, "sure": False,
                                                 "why": given.get("description") if shell else None,
                                                 "behind": bool(given.get("run_in_background")),
                                                 "stops": given.get("task_id") if part["name"] == "TaskStop" else None}
                    elif part["type"] == "tool_result":
                        call, told = found.get(part["tool_use_id"]), entry.get("toolUseResult")
                        if not call:
                            continue
                        task = told.get("backgroundTaskId") if isinstance(told, dict) else None
                        if isinstance(task, str):   # also one that was moved to the background when it had begun
                            call["behind"], call["sure"], tasks[task] = True, True, call
                        elif isinstance(call["stops"], str) and not part.get("is_error"):
                            over(tasks.get(call["stops"]), at)
                        elif call["behind"] and part.get("is_error"):
                            call["why"] = None      # it never began, so it explains nothing
                        if not call["behind"] or part.get("is_error"):  # one in the background goes on after its answer, unless it never began
                            over(call, at)
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                gap = gap or isinstance(entry, dict) and entry.get("type") == "assistant"    # it may have asked for a command
        if gap and damaged is not None:
            damaged.append(os.fstat(file.fileno()).st_mtime)
    return list(found.values())


def running(home: Path, sid: str, record: dict) -> list[dict] | None:
    """The shell commands of this session, its subagents included, that have not ended. None if that is not known.
    What began before the session's present process did, or before the session was opened in it, went with the last one."""
    began = [record.get("startedAt"), record.get("sessionSince") or 0]
    all_logs, damaged = logs(home, sid), []
    if not any(log.stem == sid for log in all_logs) or not all(isinstance(at, (int, float)) for at in began) or not is_running(record.get("pid")):
        return None
    left = [(log, c) for log in all_logs for c in calls(log, damaged) if c["shell"] and c["to"] == math.inf and c["from"] >= max(began) / 1000]
    if any(c["twice"] for _, c in left) or any(at >= max(began) / 1000 for at in damaged):
        return None
    return [{"why": c["why"][:TEXT] if isinstance(c["why"], str) else "", "from": c["from"], "behind": c["sure"],
             "sub": log.parent.name == "subagents"} for log, c in left]


def history(home: Path, sid: str) -> list[dict]:
    """Every call of this session; none at all if one of its logs is too long or cannot be read."""
    try:
        all_logs = logs(home, sid)
        if any(log.stat().st_size > LOG_BYTES for log in all_logs):     # known before anything is read
            return []
        return [c for log in all_logs for c in calls(log)]
    except OSError:
        return []


def said(home: Path, sid: str, file: str, read: Callable[[Path, str], list[dict]] = history) -> str:
    """What this session said the command was for that ran when `file` got its present time. Empty unless that
    was its only call then, and is over."""
    wrote = os.stat(file).st_mtime
    ran = [c for c in read(home, sid) if c["from"] <= wrote <= c["to"]]
    return ran[0]["why"][:TEXT] if len(ran) == 1 and ran[0]["to"] < math.inf and isinstance(ran[0]["why"], str) else ""


def main() -> None:
    asked, home = json.loads(sys.stdin.buffer.read()), Path.home()

    def tell(answer: dict) -> None:
        print(json.dumps(answer), flush=True)

    known = records(home)
    if asked.get("open") or asked.get("where"):
        for sid, data in known.items():
            if is_running(data.get("pid")):
                tell({"session": sid, "name": data["name"], "derived": data.get("nameSource") == "derived"} if asked.get("open") else
                     {"session": sid, "cwd": data.get("cwd"), "pid": data.get("pid"), "started": data.get("startedAt")})
        return
    if "running" in asked:
        for sid in asked["running"]:
            try:
                tell({"session": sid, "running": running(home, sid, known.get(sid, {}))})
            except OSError:
                tell({"session": sid, "running": None})
        return
    # A name that Claude Code made up itself says nothing.
    known = {sid: data["name"] for sid, data in known.items() if data.get("nameSource") != "derived"}
    for sid in asked["sessions"]:
        agent = "Claude Code" if known.get(sid) or logs(home, sid) else "Codex" if is_codex(home, sid) else ""
        tell({"session": sid, "agent": agent, "name": known.get(sid, "")[:TEXT]})
    once = functools.lru_cache(maxsize=None)(history)    # one message can name many files of one session
    for n, (sid, file) in enumerate(asked["changes"]):
        try:
            tell({"change": n, "said": said(home, sid, file, once)})
        except OSError:
            continue


if __name__ == "__main__":
    main()
