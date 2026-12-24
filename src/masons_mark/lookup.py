"""Who a session is, and what it said it was doing. Runs in a process of its own, for `masons_mark.words`.

Reads, and writes nothing: the names Claude Code keeps of its open sessions, and the session's own log,
which has every command with the description the agent gave it and the time it ran. Whoever asks waits
two seconds at most and then does without, so a folder that hangs, a log that is damaged or a format
that changes costs a few words of a message and nothing else.

Question, on stdin: {"sessions": [id], "changes": [[id, file]]}. Answer, one JSON line each as soon as it is
known: {"session": id, "agent": "Claude Code", "name": "..."} and {"change": n, "said": "..."}.
Or {"open": true}: every session of Claude Code that is open, with its name and whether that is "derived" (made up).
"""

from __future__ import annotations

import glob
import itertools
import json
import math
import os
import stat
import sys
from datetime import datetime
from pathlib import Path

NAME_BYTES = 64 * 1024
NAME_FILES = 1000
TEXT = 1000                     # characters of a name or a description that are passed on
LOG_BYTES = 32 * 1024 * 1024    # of a session with a longer log nothing is quoted: half a log cannot say what else was running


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


def calls(log: Path) -> list[dict]:
    """The tool calls in this log: from when to when each ran, and for a shell command what it was for.
    A call that starts a subagent is left out; what that does is in a log of its own."""
    with log.open("rb") as file:
        lines = file.read(LOG_BYTES).split(b"\n")
    found: dict[str, dict] = {}
    for line in lines:
        if b'"tool_use"' not in line and b'"tool_result"' not in line:
            continue
        try:
            entry = json.loads(line)
            if entry.get("type") not in ("assistant", "user"):
                continue
            at = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).timestamp()
            for part in entry["message"]["content"]:
                if part["type"] == "tool_use" and part["name"] not in ("Agent", "Task"):
                    given = part["input"]
                    if part["id"] in found:     # two calls with one id: neither explains anything
                        found[part["id"]].update(to=math.inf, why=None, behind=True)
                    else:
                        found[part["id"]] = {"from": at, "to": math.inf, "why": given.get("description") if part["name"] == "Bash" else None,
                                             "behind": bool(given.get("run_in_background"))}
                elif part["type"] == "tool_result":
                    call = found.get(part["tool_use_id"])
                    if call and not call["behind"]:     # one in the background goes on after its answer
                        call["to"] = at
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            continue
    return list(found.values())


def said(home: Path, sid: str, file: str) -> str:
    """What this session said the command was for that ran when `file` got its present time. Empty unless that
    was its only call then, and is over. One in the background, or whose end is not in the log, counts as running ever since."""
    wrote, all_logs = os.stat(file).st_mtime, logs(home, sid)
    if any(log.stat().st_size > LOG_BYTES for log in all_logs):
        return ""
    ran = [c for log in all_logs for c in calls(log) if c["from"] <= wrote <= c["to"]]
    return ran[0]["why"][:TEXT] if len(ran) == 1 and ran[0]["to"] < math.inf and isinstance(ran[0]["why"], str) else ""


def main() -> None:
    asked, home = json.loads(sys.stdin.buffer.read()), Path.home()

    def tell(answer: dict) -> None:
        print(json.dumps(answer), flush=True)

    known = records(home)
    if asked.get("open"):
        for sid, data in known.items():
            if is_running(data.get("pid")):
                tell({"session": sid, "name": data["name"], "derived": data.get("nameSource") == "derived"})
        return
    # A name that Claude Code made up itself says nothing.
    known = {sid: data["name"] for sid, data in known.items() if data.get("nameSource") != "derived"}
    for sid in asked["sessions"]:
        agent = "Claude Code" if known.get(sid) or logs(home, sid) else "Codex" if is_codex(home, sid) else ""
        tell({"session": sid, "agent": agent, "name": known.get(sid, "")[:TEXT]})
    for n, (sid, file) in enumerate(asked["changes"]):
        try:
            tell({"change": n, "said": said(home, sid, file)})
        except OSError:
            continue


if __name__ == "__main__":
    main()
