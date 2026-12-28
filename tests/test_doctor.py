"""`masons-mark doctor`: each fault is found, and what cannot be seen is never called fine."""

from __future__ import annotations

import json
import shutil
import sys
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
    entry = [{**({} if matcher is None else {"matcher": matcher}), "hooks": [{"type": "command", "command": "masons-mark hook"}]}]
    s.write(".claude/settings.json", json.dumps({"hooks": {"PreToolUse": entry, "PostToolUse": entry}}))
    assert D.agents(s.repo)["Claude Code"] == "ok"


def told(s: Story, starts: list[tuple[str, str]], ends: list[tuple[str, str]]) -> str:
    """What the doctor says of Claude Code with these (matcher, command) hooks."""
    hooks = {event: [{"matcher": m, "hooks": [{"type": "command", "command": c}]} for m, c in given]
             for event, given in (("PreToolUse", starts), ("PostToolUse", ends))}
    s.write(".claude/settings.json", json.dumps({"hooks": hooks}))
    return D.agents(s.repo)["Claude Code"]


HOOK, ALL = "masons-mark hook", "Edit|Write|MultiEdit|Bash"


@pytest.mark.parametrize(("starts", "ends", "state"), [
    ([("Edit", HOOK)], [("Write", HOOK)], "ends_only"),                       # found in review: two halves of two tools are no pair
    ([(ALL, HOOK)], [("Edit|Write|MultiEdit", HOOK)], "starts_only"),
    ([("Edit|Write", HOOK)], [(ALL, HOOK)], "ends_only"),
    ([("Edit|Bash", HOOK)], [("Edit|Bash", HOOK)], "partial"),
    ([("Edit", HOOK), ("Write", HOOK)], [("Edit|Write", HOOK)], "ok"),        # in pieces is fine
    ([("Edit|Write", HOOK)], [("Edit|Write", HOOK)], "ok"),                   # shell calls may be left out, on both sides
    ([(ALL, HOOK), ("Bash", "./gate.sh")], [(ALL, HOOK)], "ok"),              # another hook beside it
    ([(ALL, "./my-hook.sh")], [(ALL, HOOK)], "unverified"),
    ([("Edit.*", HOOK)], [("Edit.*", HOOK)], "partial"),
    ([("^(Edit|Write)$", HOOK)], [(ALL, HOOK)], "ends_only"),                 # the shell, at its end alone
    ([("[", HOOK)], [(ALL, HOOK)], "unverified"),
    ([("(Edit|Write).*", HOOK)], [("Edit|Write|MultiEdit", HOOK)], "unverified"),   # a part of the name MultiEdit: that depends on the agent
])
def test_each_tool_needs_both_halves(s, starts, ends, state):
    assert told(s, starts, ends) == state


@pytest.mark.parametrize("command", [
    "echo masons-mark hook", "true # masons-mark hook", "masons-mark hook --help", "masons-mark status hook", "masons-mark hook || true", "false && masons-mark hook",
    "./masons-mark hook", "$TOOLS/masons-mark hook", "my-masons-mark hook", "python -c 'print(\"masons-mark\")' hook", "masons-mark 'hook",
    "masons-mark\nhook", "python3-config -m masons_mark hook", "/bin/true;/opt/masons-mark hook", "masons-mark hook;", "/opt/$X/masons-mark hook"])
def test_a_command_that_only_looks_like_the_hook_is_not_called_fine(s, command):
    assert told(s, [(ALL, command)], [(ALL, command)]) == "not_seen"
    assert told(s, [(ALL, command)], [(ALL, HOOK)]) == "unverified"


def test_a_hook_with_a_condition_may_not_run(s):
    plain = {"type": "command", "command": HOOK}
    for more, state in (({"timeout": 5}, "ok"), ({"if": "Bash(git *)"}, "unverified"), ({"type": "prompt"}, "unverified")):
        s.write(".claude/settings.json", json.dumps({"hooks": {"PreToolUse": [{"hooks": [{**plain, **more}]}], "PostToolUse": [{"hooks": [plain]}]}}))
        assert D.agents(s.repo)["Claude Code"] == state, more


def test_a_condition_on_one_side_only(s):
    """Found in review: with everything else in order, a conditional hook for Bash at the start alone was called fine."""
    plain, some = {"type": "command", "command": HOOK}, {"type": "command", "command": HOOK, "if": "Bash(git *)"}
    whole = [{"matcher": "Edit|Write", "hooks": [plain]}]
    for start, end, state in (([], [], "ok"), ([some], [], "unverified"), ([], [some], "unverified"), ([some, plain], [plain], "ok"),
                              ([{**some, "command": "./my-guard"}], [], "ok")):
        hooks = {"PreToolUse": whole + [{"matcher": "Bash", "hooks": start}], "PostToolUse": whole + [{"matcher": "Bash", "hooks": end}]}
        s.write(".claude/settings.json", json.dumps({"hooks": hooks}))
        assert D.agents(s.repo)["Claude Code"] == state, (start, end)
    s.write(".claude/settings.json", json.dumps({"hooks": {"PreToolUse": [{"hooks": [some]}]}}))
    assert D.agents(s.repo)["Claude Code"] == "unverified"


def test_codex_has_tools_of_its_own(s):
    """Found in review: a hook for every tool at the start and the shipped one at the end, a fault for want of a tool that Codex does not have."""
    hooks = json.loads(CODEX)["hooks"]
    for group in hooks["PreToolUse"]:
        group.pop("matcher", None)
    s.write(".codex/hooks.json", json.dumps({"hooks": hooks}))
    assert D.agents(s.repo)["Codex"] == "ok"


def test_the_commands_that_it_knows(s, tmp_path):
    from masons_mark import install
    tool = tmp_path / "masons-mark"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    (tmp_path / "home").mkdir()
    shutil.copy2(tool, tmp_path / "home/masons-mark")
    for cmd in ([str(tool)], install.default_command(), [sys.executable, "-m", "masons_mark"], ["uvx", "masons-mark"], ["uv", "run", "masons-mark"]):
        s.write(".claude/settings.json", json.dumps(claude_settings(cmd)))
        assert D.agents(s.repo)["Claude Code"] == "ok", cmd
    assert told(s, [(ALL, "~/masons-mark hook")], [(ALL, HOOK)]) == "ok"
    tool.unlink()
    s.write(".claude/settings.json", json.dumps(claude_settings([str(tool)])))
    code, answer = doctor(s)
    assert (code, of(answer, "Claude Code"), D.agents(s.repo)["Claude Code"]) == (1, "fault", "broken")


def test_hooks_that_are_switched_off(s):
    s.write(".claude/settings.json", json.dumps(claude_settings()))
    s.write(".claude/settings.local.json", json.dumps({"disableAllHooks": True}))
    code, answer = doctor(s)
    assert (code, of(answer, "Claude Code"), D.agents(s.repo)["Claude Code"]) == (1, "fault", "off")
    s.write(".claude/settings.local.json", json.dumps({"disableAllHooks": False}))
    assert D.agents(s.repo)["Claude Code"] == "ok"


def test_the_shim_of_another_hook(s):
    """Found in review: intact and able to run, but in this place it lets every commit through."""
    hooks = s.repo / ".git/hooks"
    shutil.copy2(hooks / "post-commit", hooks / "pre-commit")
    code, answer = doctor(s)
    assert code == 1 and of(answer, "git hook pre-commit") == "fault" and of(answer, "git hook post-commit") == "ok"
    s.run([*MM, "install"])
    assert set(D.git_hooks(s.repo).values()) == {"ok"}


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
