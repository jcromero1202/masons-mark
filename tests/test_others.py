"""Notes about sessions that open and close, and messages that would reach the wrong session."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import time

import pytest

from masons_mark import cli, others, words
from masons_mark import ledger as L
from masons_mark import turns as T
from test_turns import C
from test_words import Logged

from conftest import A, B, as_session, edit, git

HELLO = "Other agent sessions are open in this working tree: "


@pytest.fixture()
def tree(repo, monkeypatch):
    monkeypatch.setenv("MASONS_MARK_NOTES", "1")
    monkeypatch.setenv("MASONS_MARK_LABELS", "1")
    monkeypatch.setenv("HOME", str(repo.parent / "home"))
    monkeypatch.setattr(words, "SECS", 60.0)        # a slow machine is no finding here
    monkeypatch.setattr(cli, "HOOK_SECS", 60)
    return Logged(repo)


# ── opened and closed ────────────────────────────────────────────────────────


def test_each_change_is_told_once(tree):
    assert tree.bash(A, "ls") == ""
    assert tree.bash(B, "ls") == f"{HELLO}Claude Code session aaaaaaaa. `masons-mark status` shows their files."
    assert tree.bash(A, "ls") == "Claude Code session bbbbbbbb opened in this working tree."
    assert tree.bash(A, "ls") == tree.bash(B, "ls") == ""
    tree.close(B)
    assert tree.bash(A, "ls") == "Claude Code session bbbbbbbb closed."
    assert tree.bash(A, "ls") == ""
    assert tree.bash(B, "ls") == ""
    assert tree.bash(A, "ls") == "Claude Code session bbbbbbbb opened in this working tree."


def test_the_edit_tool_tells_it_too_and_names_are_used(tree):
    tree.name(A, "Fix the login")
    tree.log(A)
    tree.bash(A, "ls")
    given = {"file_path": str(tree.path / "f.txt")}
    tree.hook(B, "PreToolUse", "Edit", given, "1")
    assert tree.hook(B, "PostToolUse", "Edit", given, "1").startswith(f'{HELLO}Claude Code session aaaaaaaa ("Fix the login"). ')


def test_a_closed_session_and_the_lines_it_left(tree):
    tree.run("echo x > g.txt; git add g.txt; git commit -qm g")
    tree.bash(A, "ls")
    tree.bash(B, "echo y >> g.txt")
    tree.edit(B, 3, "B")
    tree.bash(A, "ls")
    tree.close(B)
    assert "session bbbbbbbb closed. It left uncommitted lines in f.txt, g.txt." in tree.bash(A, "ls")


def test_a_session_whose_agent_died_has_closed_and_a_quiet_one_has_not(tree, monkeypatch):
    for sid in (A, B, C):
        tree.bash(sid, "ls")
    tree.bash(A, "ls")
    gone = subprocess.Popen(["true"])
    gone.wait()
    with T._locked(tree.path) as state:
        state["sessions"][B].update(agent=[gone.pid, "Mon Jan  1 00:00:00 2024"], host=T._host())
        state["sessions"][C]["seen"] = time.time() - L.DEFAULT_LIVE_TTL_SECS - 60
    assert tree.bash(A, "ls") == ""             # looked a moment ago
    monkeypatch.setattr(others, "LOOK_SECS", 0)
    assert tree.bash(A, "ls") == "Claude Code session bbbbbbbb closed."
    tree.bash(C, "ls")
    assert tree.bash(A, "ls") == ""             # the quiet one is back, but it never left


def test_a_session_that_came_and_went_unseen_is_not_mentioned(tree):
    tree.bash(A, "ls")
    tree.bash(B, "ls")
    tree.close(B)
    assert tree.bash(A, "ls") == ""


def test_notes_off_and_damaged_memory(tree, monkeypatch):
    tree.bash(B, "ls")
    tree.bash(A, "ls")
    [told] = [p for p in L.state_root(tree.path).rglob("*.told/*") if p.stem == L._digest(A)]
    for text in ("", "{", "[]", '{"open": 3}'):
        told.write_text(text)
        assert tree.bash(A, "ls").startswith(HELLO)
    tree.bash(C, "ls")
    monkeypatch.setenv("MASONS_MARK_NOTES", "0")
    assert tree.bash(A, "ls") == ""


def test_a_note_that_fails_costs_nothing(tree, monkeypatch):
    tree.bash(A, "ls")
    monkeypatch.setattr(others, "news", lambda *a: 1 / 0)
    monkeypatch.setattr(others, "wrong_reader", lambda *a: 1 / 0)
    assert tree.bash(B, "ls") == "" and send(tree, "x", "y") == ""


def test_a_hook_that_was_slow_does_not_look_for_others(tree, monkeypatch):
    tree.bash(A, "ls")
    monkeypatch.setattr(cli, "HOOK_SECS", others.NEWS_SECS - 1)
    assert tree.bash(B, "ls") == ""
    monkeypatch.setattr(cli, "HOOK_SECS", 60)
    assert tree.bash(B, "ls").startswith(HELLO)


def test_news_never_holds_back_what_is_known_already(tree, monkeypatch):
    tree.bash(A, "ls")
    tree.edit(A, 3, "A")
    looked = []
    monkeypatch.setattr(others, "news", lambda *given: looked.append(given) or "news")
    given = {"file_path": str(tree.path / "f.txt")}
    tree.hook(B, "PreToolUse", "Edit", given, "1")
    assert tree.hook(B, "PostToolUse", "Edit", given, "1").startswith("Shared file: f.txt") and not looked
    assert tree.bash(B, "ls") == "news"


def test_the_tree_is_looked_at_once_for_all_that_closed(tree, monkeypatch):
    for sid in (A, B, C, A):
        tree.bash(sid, "ls")
    tree.close(B)
    tree.close(C)
    calls, real = [], L.dirty_paths
    monkeypatch.setattr(others.L, "dirty_paths", lambda *a, **k: calls.append(k) or real(*a, **k))
    state = T._load(T._state_path(tree.path))
    assert others._left(tree.path, state, [B, C]) == {B: "", C: ""} and len(calls) == 1
    assert others._left(tree.path, state, []) == {} and len(calls) == 1


def test_only_ids_are_kept(tree):
    tree.name(A, "Fix the login")
    tree.bash(A, "ls")
    tree.bash(B, "ls")
    kept = [json.loads(p.read_text()) for p in L.state_root(tree.path).rglob("*.told/*")]
    assert len(kept) == 2 and all(set(k) == {"open", "sessions", "ended"} for k in kept)
    assert "login" not in json.dumps(kept)


# ── messages ─────────────────────────────────────────────────────────────────


def here(tree, sid: str, name: str, n: int, **more) -> None:
    tree.name(sid, name, n, pid=os.getpid(), **more)


def send(tree, to: object, text: object, sid: str = C) -> str:
    given = {"session_id": sid, "cwd": str(tree.path), "hook_event_name": "PreToolUse", "tool_name": "SendMessage",
             "tool_input": {"to": to, "message": text}}
    out = io.StringIO()
    with pytest.MonkeyPatch.context() as patch, contextlib.redirect_stdout(out):
        for name, value in as_session(sid).items():
            patch.setenv(name, value)
        assert cli._message_hook(given) == 0
    said = json.loads(out.getvalue())["hookSpecificOutput"] if out.getvalue() else {}
    return "DENY " + said["permissionDecisionReason"] if said else ""


def test_a_message_about_another_sessions_work_is_stopped(tree):
    here(tree, A, "Login", 1)
    here(tree, B, "Totals", 2)
    refused = send(tree, "Totals", f"Please commit what {A[:8]} left")
    assert refused == ('DENY Not sent: that name belongs to session bbbbbbbb ("Totals").\n'
                       'The message is about session aaaaaaaa ("Login"). Send it there instead.\n'
                       "If bbbbbbbb is the right one, write bbbbbbbb in the message and send it again.")
    assert send(tree, "Totals", f"Please commit what {A[:8]} left, bbbbbbbb") == ""
    assert send(tree, "Login", f"Please commit what {A} left") == ""
    assert send(tree, "Totals", "Are you done?") == ""
    assert send(tree, "Totals", {"kind": "x", "about": A}).startswith("DENY")
    here(tree, C, "Mine", 3)
    assert send(tree, "Totals", f"This is {C[:8]}. Are you done?") == ""    # about nobody but the sender


def test_a_message_leaves_no_trace_of_its_sender(tree):
    """A session that only writes messages does not become one that holds others back."""
    here(tree, A, "Login", 1)
    tree.edit(C, 3, "C")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in L.state_root(tree.path).rglob("*") if p.is_file()}
    assert send(tree, "Login", "Are you done?") == ""
    here(tree, B, "Totals", 2)
    assert send(tree, "Login", f"about {B}").startswith("DENY")
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in L.state_root(tree.path).rglob("*") if p.is_file()} == before


def test_two_ids_that_begin_the_same_have_a_way_through(tree):
    twin = A[:8] + "-9999-4999-8999-999999999999"
    here(tree, A, "proj-1f", 1, nameSource="derived")
    here(tree, twin, "Other", 2)
    refused = send(tree, "proj-1f", "Are you done?")
    assert f"write {A} in the message" in refused
    assert send(tree, "proj-1f", f"Are you done, {A[:8]}?").startswith("DENY")
    assert send(tree, "proj-1f", f"Are you done, {A}?") == ""


def test_a_commit_speaks_for_the_session_that_made_it(tree):
    here(tree, B, "Totals", 2)
    edit(tree.path, A, "line 3\n", "line 3 by A\n")
    assert tree.commit(A, "f.txt").returncode == 0
    sha = git(tree.path, "rev-parse", "HEAD").stdout.strip()
    refused = send(tree, "Totals", f"Is {sha[:9]} yours?")
    assert (f"The message is about {sha[:9]}, which was committed by session aaaaaaaa, which is not open in Claude Code, "
            "so nobody would read it there.") in refused
    assert send(tree, "Totals", "Is 0123456 yours?") == ""


def test_a_name_that_claude_code_made_up_needs_the_id(tree):
    here(tree, A, "proj-1f", 1, nameSource="derived")
    assert "Claude Code made it up: it is not an id" in send(tree, "proj-1f", "Are you done?")
    assert send(tree, "proj-1f", "Are you done, aaaaaaaa?") == ""


def test_a_name_that_two_sessions_have_needs_its_reference(tree):
    here(tree, A, "Login", 1)
    here(tree, B, "Login", 2)
    assert "2 open sessions have that name: " in send(tree, "Login", "Are you done?")
    assert send(tree, "Login [ab12]", "Are you done?") == ""
    assert send(tree, "Login", "Are you done?", sid=A) == ""


@pytest.mark.parametrize("to", ["helper", "uds:/tmp/x", "", None, 3, "Gone", "*"])
def test_what_is_not_the_name_of_an_open_session_is_not_judged(tree, to):
    here(tree, A, "Login", 1)
    gone = subprocess.Popen(["true"])
    gone.wait()
    tree.name(B, "Gone", 2, pid=gone.pid, nameSource="derived")
    assert send(tree, to, f"about {A}") == ""


def test_any_doubt_lets_a_message_go(tree, monkeypatch):
    here(tree, A, "proj-1f", 1, nameSource="derived")
    assert send(tree, "proj-1f", "x").startswith("DENY")
    helper = tree.path.parent / "helper.py"
    monkeypatch.setattr(words, "LOOKUP", helper)
    for source in ("raise SystemExit(1)", "print('{')", "print('{}')", "print('[1]')", "import time; time.sleep(600)"):
        monkeypatch.setattr(words, "SECS", 2.0 if "sleep" in source else 60.0)
        monkeypatch.setattr(words, "_spent", 0.0)
        helper.write_text(source)
        assert send(tree, "proj-1f", "x") == "", source


@pytest.mark.parametrize("name", ["MASONS_MARK_NOTES", "MASONS_MARK_LABELS", "MASONS_MARK_TURNS"])
def test_the_check_can_be_turned_off(tree, monkeypatch, name):
    here(tree, A, "proj-1f", 1, nameSource="derived")
    monkeypatch.setenv(name, "0")
    assert send(tree, "proj-1f", "x") == ""


def test_the_settings_send_messages_to_a_hook_of_their_own():
    from masons_mark.install import claude_settings
    files, messages = claude_settings()["hooks"]["PreToolUse"]
    assert "SendMessage" not in files["matcher"] and files["hooks"][0]["command"] == "masons-mark hook"
    assert messages["matcher"] == "SendMessage" and messages["hooks"][0]["command"] == "masons-mark message-hook"


def test_to_the_other_hook_a_message_is_any_call(tree):
    """Settings that send every tool to `hook` keep what they had: a session that writes a message is alive."""
    here(tree, A, "proj-1f", 1, nameSource="derived")
    tree.edit(C, 3, "C")
    [live] = [p for p in (L.state_root(tree.path) / "live").glob("*") if p.read_text().strip() == C]
    os.utime(live, (1000, 1000))
    assert send(tree, "proj-1f", "x").startswith("DENY") and live.stat().st_mtime == 1000
    assert tree.hook(C, "PreToolUse", "SendMessage", {"to": "proj-1f", "message": "x"}, "m") == ""
    assert live.stat().st_mtime > 1000
