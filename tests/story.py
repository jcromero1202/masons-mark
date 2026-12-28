"""Made-up repositories in which made-up sessions work, through the real hooks."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from conftest import MM

A, B = "claude-anna", "codex-bram"
GREET = '''def hello(name):
    return "hello " + name


def tidy(name):
    return name.strip()


def goodbye(name):
    return "bye " + name
'''
TEST = '''from greet import hello

assert hello(" Ada ") == "hello, Ada!", hello(" Ada ")
print("1 test passed")
'''


class Story:
    """A repository, and what its sessions do."""

    def __init__(self, folder: Path, *, hooks: bool = True) -> None:
        self.repo, self.calls = folder, 0
        folder.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Demo Person")
        self.git("config", "user.email", "demo@example.invalid")
        self.write("greet.py", GREET)
        self.write("notes.txt", "one\ntwo\nthree\n")
        self.write("test_greet.py", TEST)
        self.git("add", "-A")
        self.git("commit", "-qm", "Start")
        if hooks:
            self.run([*MM, "install"])

    def run(self, args: list[str], *, session: str = "", given: str = "", check: bool = True, more: dict | None = None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MASONS_MARK_", "GIT_")) and k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID")}
        if session:
            env["MASONS_MARK_SESSION"] = session
        env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        return subprocess.run(args, cwd=self.repo, env={**env, **(more or {})}, input=given, capture_output=True, text=True, check=check, timeout=120)

    def git(self, *args: str, session: str = "", check: bool = True) -> str:
        return self.run(["git", *args], session=session, check=check).stdout

    def write(self, rel: str, text: str) -> None:
        (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / rel).write_text(text, encoding="utf-8")

    def _tell(self, event: str, session: str, tool: str, given: dict) -> str:
        said = self.run([*MM, "hook"], given=json.dumps({"hook_event_name": event, "session_id": session, "tool_name": tool,
                        "tool_input": given, "tool_use_id": f"call-{self.calls}", "cwd": str(self.repo)})).stdout
        return json.loads(said)["hookSpecificOutput"].get("permissionDecisionReason", "") if said.strip() else ""

    def edit(self, session: str, rel: str, before: str, after: str) -> str:
        """An edit with the edit tool of an agent. Returns the refusal, if there is one."""
        self.calls += 1
        given = {"file_path": str(self.repo / rel)}
        if refused := self._tell("PreToolUse", session, "Edit", given):
            return refused
        full = self.repo / rel
        text = full.read_text(encoding="utf-8") if full.exists() else ""
        if before not in text:
            raise ValueError(f"{before!r} is not in {rel}")
        self.write(rel, text.replace(before, after, 1) if before else text + after)
        self._tell("PostToolUse", session, "Edit", given)
        return ""

    def shell(self, session: str, command: str) -> str:
        """A shell command of an agent. Returns the refusal, if there is one."""
        self.calls += 1
        if refused := self._tell("PreToolUse", session, "Bash", {"command": command}):
            return refused
        self.run(["bash", "-c", command])
        self._tell("PostToolUse", session, "Bash", {"command": command})
        return ""

    def by_hand(self, rel: str, before: str, after: str) -> None:
        """A change that nobody reports."""
        self.write(rel, (self.repo / rel).read_text(encoding="utf-8").replace(before, after, 1))

    def quiet(self, session: str, hours: float = 9) -> None:
        """Let this session have been silent for so long."""
        then = time.time() - hours * 3600
        for mark in (self.repo / ".git/masons-mark/live").iterdir():
            if mark.read_text(encoding="utf-8").strip() == session:
                os.utime(mark, (then, then))
        for path in (self.repo / ".git/masons-mark/turns").glob("*.json"):
            state = json.loads(path.read_text(encoding="utf-8"))
            if session in state["sessions"]:
                state["sessions"][session]["seen"] = then
                path.write_text(json.dumps(state), encoding="utf-8")


def two_edits(s: Story, first: str, second: str) -> None:
    s.edit(first, "greet.py", '"hello " + name', '"hello, " + name + "!"')
    s.edit(second, "greet.py", '"bye " + name', '"goodbye, " + name')


def one_author(s: Story) -> None:
    """Both edits are Anna's."""
    two_edits(s, A, A)


def two_authors(s: Story) -> None:
    """The very same final text, and one edit is Bram's."""
    two_edits(s, A, B)


def leaning(s: Story) -> None:
    """Anna's test passes in the shared folder only because of a line that Bram has not committed."""
    s.edit(A, "greet.py", '    return "hello " + name', '    return "hello, " + tidy(name) + "!"')
    s.edit(B, "greet.py", "    return name.strip()", "    return name.strip().title()")
    s.edit(A, "test_greet.py", 'hello(" Ada ") == "hello, Ada!", hello(" Ada ")', 'hello(" ada ") == "hello, Ada!", hello(" ada ")')


def shell(s: Story) -> None:
    """Bram changed notes.txt with a shell command. Anna's edit is in another file."""
    s.edit(A, "greet.py", '"hello " + name', '"hello, " + name + "!"')
    s.shell(A, "true")
    s.shell(B, "printf 'one, by Bram\\ntwo\\nthree\\n' > notes.txt")


def unreported(s: Story) -> None:
    """Anna edited notes.txt, and so did somebody who told nobody."""
    s.shell(A, "true")
    s.edit(A, "notes.txt", "one", "one, by Anna")
    s.by_hand("notes.txt", "three", "three, by nobody known")


def adjacent(s: Story) -> None:
    """Both changed neighbouring lines, so nothing can say which new line replaces which old one."""
    s.edit(A, "notes.txt", "one", "one, by Anna")
    s.edit(B, "notes.txt", "two", "two, by Bram")
