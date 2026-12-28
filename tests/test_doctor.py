"""`masons-mark doctor`: each fault is found, and what cannot be seen is never called fine."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from masons_mark import doctor as D
from masons_mark.install import claude_settings
from story import A, Story

from conftest import MM

CODEX = (Path(__file__).parent.parent / "examples/codex-hooks.json").read_text()


@pytest.fixture
def s(tmp_path, monkeypatch) -> Story:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MASONS_MARK_STATE_DIR")
    return Story(tmp_path / "repo")


def doctor(s: Story) -> tuple[int, dict]:
    before = {p: p.read_bytes() for p in s.repo.rglob("*") if p.is_file()}
    out = s.run([*MM, "doctor", "--json"], check=False)
    assert {p: p.read_bytes() for p in s.repo.rglob("*") if p.is_file()} == before, "the doctor changed something"
    assert not out.stderr
    answer = json.loads(out.stdout)
    words = s.run([*MM, "doctor"], check=False)
    assert words.returncode == out.returncode and all(c["text"] in words.stdout for c in answer["checks"])
    return out.returncode, answer


def of(answer: dict, what: str) -> str:
    return next(c["state"] for c in answer["checks"] if c["what"] == what)


def settings(s: Story, *leave_out: str) -> None:
    hooks = {k: v for k, v in claude_settings()["hooks"].items() if k not in leave_out}
    s.write(".claude/settings.json", json.dumps({"hooks": hooks}))


def test_everything_in_place(s):
    settings(s)
    s.write(".codex/hooks.json", CODEX)
    code, answer = doctor(s)
    assert (code, answer["state"]) == (0, "ok") and len(answer["checks"]) == 5


def test_an_agent_not_used_here_is_not_called_fine(s):
    settings(s)
    code, answer = doctor(s)
    assert (code, answer["state"], of(answer, "Claude Code"), of(answer, "Codex")) == (0, "unknown", "ok", "unknown")


def test_a_script_of_your_own_is_not_known(s):
    entry = [{"matcher": "*", "hooks": [{"type": "command", "command": "./my-hook.sh"}]}]
    s.write(".claude/settings.json", json.dumps({"hooks": {"PreToolUse": entry, "PostToolUse": entry}}))
    code, answer = doctor(s)
    assert (code, answer["state"], of(answer, "Claude Code")) == (0, "unknown", "unknown")


@pytest.mark.parametrize(("left_out", "state"), [("PreToolUse", "ends_only"), ("PostToolUse", "starts_only")])
def test_half_of_the_reports(s, left_out, state):
    settings(s, left_out)
    code, answer = doctor(s)
    assert (code, of(answer, "Claude Code"), D.agents(s.repo)["Claude Code"]) == (1, "fault", state)


def test_a_matcher_that_leaves_edits_out(s):
    hooks = claude_settings()["hooks"]
    hooks["PreToolUse"][0]["matcher"] = "Bash"
    s.write(".claude/settings.json", json.dumps({"hooks": hooks}))
    assert D.agents(s.repo)["Claude Code"] == "ends_only"


@pytest.mark.parametrize("text", ["{", "[]", '{"hooks": []}', '{"hooks": {"PreToolUse": 1}}', '{"hooks": {"PreToolUse": [1]}}', "\udcff"])
def test_settings_that_cannot_be_read(s, text):
    (s.repo / ".claude").mkdir()
    (s.repo / ".claude/settings.json").write_bytes(text.encode("utf-8", "surrogateescape"))
    code, answer = doctor(s)
    assert (code, of(answer, "Claude Code")) == (1, "fault")


@pytest.mark.parametrize("matcher", ["*", "", None])
def test_a_hook_for_every_tool(s, matcher):
    entry = [{**({} if matcher is None else {"matcher": matcher}), "hooks": [{"type": "command", "command": "/opt/bin/masons-mark hook"}]}]
    s.write(".claude/settings.json", json.dumps({"hooks": {"PreToolUse": entry, "PostToolUse": entry}}))
    assert D.agents(s.repo)["Claude Code"] == "ok"


def test_a_message_hook_reports_no_edit(s):
    entry = [{"hooks": [{"type": "command", "command": "masons-mark message-hook"}]}]
    s.write(".claude/settings.json", json.dumps({"hooks": {"PreToolUse": entry, "PostToolUse": entry}}))
    assert D.agents(s.repo)["Claude Code"] == "not_seen"


def test_git_hooks(s):
    hook = s.repo / ".git/hooks/pre-commit"
    text = hook.read_text()
    hook.chmod(0o644)
    code, answer = doctor(s)
    assert code == 1 and of(answer, "git hook pre-commit") == "fault" and of(answer, "git hook post-commit") == "ok"
    hook.write_text("#!/bin/sh\nexit 0\n")
    hook.chmod(0o755)
    code, answer = doctor(s)
    assert code == 0 and of(answer, "git hook pre-commit") == "unknown"
    hook.write_text(text + "\n# changed\n")
    assert D.git_hooks(s.repo)["pre-commit"] == "unverified"
    hook.unlink()
    code, answer = doctor(s)
    assert code == 1 and of(answer, "git hook pre-commit") == "fault"


def test_a_shim_whose_tool_is_gone(s, tmp_path, monkeypatch):
    tool = tmp_path / "bin/masons-mark"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    from masons_mark import install
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    if shutil.which("masons-mark"):
        pytest.skip("masons-mark is installed for the whole machine")
    install.install(s.repo, force=True, cmd=[str(tool)])
    assert set(D.git_hooks(s.repo).values()) == {"ok"}
    tool.unlink()
    assert set(D.git_hooks(s.repo).values()) == {"broken"}


def test_a_lost_start_report_is_shown(s):
    s.by_hand("notes.txt", "one", "one, by hand")
    s.calls += 1
    s._tell("PostToolUse", A, "Edit", {"file_path": str(s.repo / "notes.txt")})
    code, answer = doctor(s)
    assert code == 1 and of(answer, "notes.txt") == "fault"
    s.git("checkout", "-q", "notes.txt")
    s.edit(A, "greet.py", "hello", "hallo")
    code, answer = doctor(s)
    assert code == 0 and all(c["what"] not in ("notes.txt", "greet.py") for c in answer["checks"])


@pytest.mark.parametrize("args", [["--jsn"], ["--json", "--json"], ["x"], [""]])
def test_a_wrong_command_line(s, args):
    out = s.run([*MM, "doctor", *args], check=False)
    assert out.returncode == 2 and not out.stdout
