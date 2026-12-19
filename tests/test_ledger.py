"""The ledger: who owns each uncommitted line, and what each session may commit.

The properties that matter, each driven to both outcomes:

* a line belongs to the session whose tool call made it appear, and only while it is
  uncommitted (a split commit by one session leaves the other's lines attributed to the
  other; a "since the last commit" shortcut would drop them);
* a commit of a shared file carries only its own lines, and the staged-line guard
  refuses a plain commit that would carry another LIVE session's lines;
* unattributed lines in a shared file refuse until claimed; a quiet session's lines are
  adopted, and the adoption is reported;
* a commit retires the credits it consumed, so a later identical line is not withheld.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import time
from collections import Counter
from pathlib import Path

import pytest

from masons_mark import ledger as L

from conftest import BASE, A, B, edit, git, shell_edit


def owners(repo: Path, rel: str = "f.txt") -> Counter:
    return Counter(o for v in L.observe(repo, rel, L.UNKNOWN).values() for o in v)


def private_index(state: Path, repo: Path) -> tuple[str, dict]:
    idx = str(state / "idx")
    env = {**os.environ, "GIT_INDEX_FILE": idx}
    git(repo, "read-tree", "HEAD", env=env)
    return idx, env


# ── identity and storage ─────────────────────────────────────────────────────


def test_session_identity_prefers_the_explicit_variable_then_codex_then_claude():
    env = {"MASONS_MARK_SESSION": "m", "CODEX_SESSION_ID": "c", "CLAUDE_CODE_SESSION_ID": "k"}
    assert L.current_session(env) == "m"
    assert L.current_session({**env, "MASONS_MARK_SESSION": " "}) == "c"
    assert L.current_session({"CLAUDE_CODE_SESSION_ID": "k"}) == "k"
    assert L.current_session({}) == ""


def test_default_state_lives_in_the_git_common_dir_private_and_content_free(repo, monkeypatch):
    monkeypatch.delenv("MASONS_MARK_STATE_DIR")
    secret = "a line nobody should find in the state dir"
    edit(repo, A, "line 3\n", f"{secret}\n")
    root = repo / ".git" / "masons-mark"
    assert root.is_dir()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    blobs = b"".join(p.read_bytes() for p in root.rglob("*") if p.is_file())
    assert blobs, "the observation must have been recorded"
    assert secret.encode() not in blobs and b"line 3" not in blobs and b"f.txt" not in blobs
    assert git(repo, "status", "--porcelain").stdout.strip() == "M f.txt", "state is never in the tree"


def test_the_state_dir_override_is_honoured(repo, state):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    assert any((state / "files").iterdir())


# ── attribution ──────────────────────────────────────────────────────────────


def test_lines_are_owned_by_the_session_whose_edit_made_them(repo):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    edit(repo, B, "line 15\n", "line 15 by B\n")
    got = owners(repo)
    assert got[A] == 2 and got[B] == 2  # each: one '-' and one '+'
    assert got[L.UNKNOWN] == 0


def test_a_change_made_between_observations_is_unknown_not_the_next_editor(repo):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    shell_edit(repo, "line 9\n", "line 9 by sed\n")
    edit(repo, B, "line 15\n", "line 15 by B\n")
    got = owners(repo)
    assert got[L.UNKNOWN] == 2 and got[B] == 2 and got[A] == 2


def test_claim_hands_unknown_lines_to_the_claimer_and_nothing_else(repo):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    shell_edit(repo, "line 9\n", "line 9 by sed\n")
    assert L.claim(repo, "f.txt", A) == (1, 1)  # one replaced line: one added, one removed
    got = owners(repo)
    assert got[A] == 2 and got[B] == 2 and got[L.UNKNOWN] == 0
    assert L.claim(repo, "f.txt", A) == (0, 0)  # nothing left to claim


def test_ownership_survives_the_other_sessions_split_commit(repo, state):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, A)
    L.touch_live(repo, B)
    idx, env = private_index(state, repo)
    assert L.stage(repo, idx, A, ["f.txt"], []).code == 0
    assert git(repo, "commit", "-q", "-m", "A only", env=env).returncode == 0
    git(repo, "reset", "-q", "--", "f.txt")
    assert "line 3 by A" in git(repo, "show", "HEAD:f.txt").stdout
    assert "line 15 by B" not in git(repo, "show", "HEAD:f.txt").stdout
    # B's line is still B's after A's commit moved HEAD.
    assert L.evaluate(repo, "f.txt", A).foreign == {B: 2}


def test_a_commit_retires_its_credits_so_a_later_identical_line_is_not_withheld(repo, state):
    """A committed a blank line; without settling, the record kept A's credit, B's later
    blank line (written by a shell call) inherited it, and B's split commit withheld it."""
    edit(repo, A, "line 3\n", "line 3\n\n")  # A adds one blank line
    L.touch_live(repo, A)
    git(repo, "add", "f.txt")
    assert git(repo, "commit", "-q", "-m", "A").returncode == 0
    L.record_commit(repo, A)  # what the post-commit hook runs
    p = repo / "f.txt"
    shell_edit(repo, "line 15\n", "line 15\n\nline 15b\n")  # B, by a shell call
    L.touch_live(repo, B)
    assert L.scan_after_shell(repo, L.UNKNOWN) == ["f.txt"]
    assert A not in owners(repo)  # the committed line's credit is gone
    idx, env = private_index(state, repo)
    assert L.stage(repo, idx, B, ["f.txt"], ["f.txt"]).code == 0
    assert git(repo, "commit", "-q", "-m", "B", env=env).returncode == 0
    L.record_commit(repo, B)
    git(repo, "reset", "-q", "--", "f.txt")  # what the lane's shared-index resync does
    assert git(repo, "show", "HEAD:f.txt").stdout == p.read_text()  # nothing stranded
    assert L.observe(repo, "f.txt", L.UNKNOWN) == {}


def test_settling_a_split_commit_keeps_the_live_peers_identical_line(repo, state):
    """The committer's own credit is debited first, so a peer's identical line survives."""
    edit(repo, A, "line 3\n", "line 3\n\n")
    edit(repo, B, "line 15\n", "line 15\n\n")
    L.touch_live(repo, A)
    L.touch_live(repo, B)
    idx, env = private_index(state, repo)
    assert L.stage(repo, idx, B, ["f.txt"], []).code == 0
    assert git(repo, "commit", "-q", "-m", "B only", env=env).returncode == 0
    git(repo, "reset", "-q", "--", "f.txt")
    L.record_commit(repo, B)
    assert owners(repo) == {A: 1}


def test_settling_when_the_committer_was_first_hands_the_identical_line_to_the_peer(repo, state):
    """Without the debit, the oldest owner (the committer) keeps the credit of the peer's
    identical line, and the peer's own commit withholds it as foreign. Both outcomes."""
    edit(repo, A, "line 3\n", "line 3\n\n")
    edit(repo, B, "line 15\n", "line 15\n\n")
    L.touch_live(repo, A)
    L.touch_live(repo, B)
    idx, env = private_index(state, repo)
    assert L.stage(repo, idx, A, ["f.txt"], []).code == 0
    assert git(repo, "commit", "-q", "-m", "A only", env=env).returncode == 0
    git(repo, "reset", "-q", "--", "f.txt")
    L.record_commit(repo, A)
    assert owners(repo) == {B: 1}
    idx2, env2 = private_index(state, repo)
    assert L.stage(repo, idx2, B, ["f.txt"], []).code == 0
    assert git(repo, "commit", "-q", "-m", "B", env=env2).returncode == 0
    git(repo, "reset", "-q", "--", "f.txt")
    assert git(repo, "show", "HEAD:f.txt").stdout == (repo / "f.txt").read_text()


# ── split staging ────────────────────────────────────────────────────────────


def test_own_content_applies_only_the_allowed_lines(repo):
    edit(repo, A, "line 3\n", "line 3 by A\nnew after 3\n")
    edit(repo, B, "line 15\n", "")
    L.touch_live(repo, B)
    v = L.evaluate(repo, "f.txt", A)
    text = L.own_content(repo, "f.txt", v.allowed).decode()
    assert "line 3 by A\nnew after 3\n" in text
    assert "line 15\n" in text  # B's deletion is NOT applied
    assert text.count("\n") == 21


def test_stage_refuses_unknown_lines_in_a_shared_file_until_claimed(repo, state, capsys):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    shell_edit(repo, "line 9\n", "line 9 by sed\n")
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    idx, env = private_index(state, repo)
    assert L.stage(repo, idx, A, ["f.txt"], []).code == 5
    assert "--claim f.txt" in capsys.readouterr().err
    assert L.stage(repo, idx, A, ["f.txt"], ["f.txt"]).code == 0
    staged = git(repo, "diff", "--cached", "HEAD", env=env).stdout
    assert "line 9 by sed" in staged and "line 3 by A" in staged and "line 15 by B" not in staged


def test_unknown_lines_pass_in_a_file_nobody_else_is_editing(repo, state):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    shell_edit(repo, "line 9\n", "line 9 by sed\n")
    idx, env = private_index(state, repo)
    assert L.stage(repo, idx, A, ["f.txt"], []).code == 0
    assert "line 9 by sed" in git(repo, "diff", "--cached", "HEAD", env=env).stdout


def test_a_quiet_sessions_lines_are_adopted_and_reported(repo, state, capsys):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    old = time.time() - L.DEFAULT_LIVE_TTL_SECS - 60
    os.utime(state / "live" / L._digest(B), (old, old))
    edit(repo, A, "line 3\n", "line 3 by A\n")
    v = L.evaluate(repo, "f.txt", A)
    assert not v.shared and v.auto_adopted == {B: 2}
    idx, _env = private_index(state, repo)
    assert L.stage(repo, idx, A, ["f.txt"], []).code == 0
    err = capsys.readouterr().err
    assert "adopting lines from a quiet session: 1 added and 1 removed line(s) from" in err


@pytest.mark.parametrize(("total", "removed", "text"), [
    (3, 0, "3 added line(s)"),
    (1, 1, "1 removed line(s)"),
    (2, 1, "1 added and 1 removed line(s)"),
])
def test_line_counts_name_additions_and_removals(total, removed, text):
    assert L.count_lines(total, removed) == text


def test_the_liveness_window_is_configurable(repo, state, monkeypatch):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    old = time.time() - 120
    os.utime(state / "live" / L._digest(B), (old, old))
    assert L.evaluate(repo, "f.txt", A).shared
    monkeypatch.setenv("MASONS_MARK_LIVE_TTL", "60")
    assert not L.evaluate(repo, "f.txt", A).shared


def test_explicit_adoption_includes_a_live_sessions_lines(repo, monkeypatch):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    assert L.evaluate(repo, "f.txt", A).shared
    monkeypatch.setenv("MASONS_MARK_ADOPT", B[:8])
    assert not L.evaluate(repo, "f.txt", A).shared


def test_identical_text_owned_by_both_sessions_is_flagged_as_ambiguous(repo, state):
    """The split matches by text. It cannot always tell whose identical line is whose,
    so the lane must report the doubt alongside the split."""
    edit(repo, B, "line 15\n", "line 15\n}\n")
    edit(repo, A, "line 3\n", "line 3\n}\n")
    L.touch_live(repo, B)
    idx, _env = private_index(state, repo)
    res = L.stage(repo, idx, A, ["f.txt"], [])
    assert res.code == 0 and res.ambiguous == {"f.txt": 1}

    git(repo, "checkout", "--", "f.txt")
    edit(repo, B, "line 15\n", "line 15\n}\n")
    edit(repo, A, "line 3\n", "line 3\n{\n")
    res = L.stage(repo, idx, A, ["f.txt"], [])
    assert res.code == 0 and res.ambiguous == {}


# ── staged-line guard ────────────────────────────────────────────────────────


def test_guard_refuses_a_plain_commit_carrying_live_foreign_lines(repo, capsys):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    git(repo, "add", "f.txt")
    env = {**os.environ, "MASONS_MARK_ENFORCE": "1"}
    assert L.guard_staged(repo, A, env=env) == L.EXIT_REFUSED
    assert "not yours" in capsys.readouterr().err
    assert L.guard_staged(repo, A, env={**env, "MASONS_MARK_ENFORCE": "0"}) == 0
    assert L.guard_staged(repo, B, env={**env, "MASONS_MARK_ADOPT": A[:8]}) == 0
    assert L.guard_staged(repo, A, env={**env, "MASONS_MARK_OFF": "1"}) == 0
    assert L.guard_staged(repo, "", env=env) == 0  # an unidentified committer owns nothing


def test_guard_passes_a_commit_of_only_your_own_lines(repo):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    v = L.evaluate(repo, "f.txt", A)
    blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
                          input=L.own_content(repo, "f.txt", v.allowed), capture_output=True,
                          check=True).stdout.decode().strip()
    git(repo, "update-index", "--cacheinfo", f"100644,{blob},f.txt")
    assert L.guard_staged(repo, A) == 0


def test_guard_ignores_files_the_ledger_never_saw(repo):
    (repo / "g.txt").write_text("fresh\n")
    git(repo, "add", "g.txt")
    assert L.guard_staged(repo, A) == 0


# ── amend detection ──────────────────────────────────────────────────────────


def test_amend_flag_detection_accepts_git_abbreviations_and_stops_at_pathspecs():
    assert L._is_amend_flag("--amend") and L._is_amend_flag("--amen") and L._is_amend_flag("--am")
    assert not L._is_amend_flag("--a") and not L._is_amend_flag("--all")
    assert not L._is_amend_flag("--amendment")


def test_parent_is_amend_reads_a_real_process_argv(tmp_path):
    script = tmp_path / "argv.sh"
    script.write_text("#!/bin/sh\nsleep 30\n")
    script.chmod(0o755)
    amend = subprocess.Popen([str(script), "commit", "--amend", "-m", "x"])
    plain = subprocess.Popen([str(script), "commit", "-m", "--amend is just a message", "--", "p"])
    after = subprocess.Popen([str(script), "commit", "-m", "x", "--", "--amend"])
    try:
        time.sleep(0.2)
        assert L.parent_is_amend(amend.pid)
        assert L.parent_is_amend(plain.pid) is False  # a message argument is one token
        assert L.parent_is_amend(after.pid) is False  # after `--` it is a pathspec
    finally:
        for p in (amend, plain, after):
            p.kill()
            p.wait()


# ── agent hook entry ─────────────────────────────────────────────────────────


def test_hook_records_edit_and_warns_once_about_a_live_peer(repo):
    full = str(repo / "f.txt")
    pre = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "session_id": B,
           "tool_input": {"file_path": full}}
    L.hook(pre)
    (repo / "f.txt").write_text(BASE.replace("line 15\n", "line 15 by B\n"))
    assert L.hook({**pre, "hook_event_name": "PostToolUse"}) is None  # B alone: silent
    pre_a = {**pre, "session_id": A}
    L.hook(pre_a)
    (repo / "f.txt").write_text((repo / "f.txt").read_text().replace("line 3\n", "line 3 A\n"))
    note = L.hook({**pre_a, "hook_event_name": "PostToolUse"})
    assert note and "f.txt" in note and "masons-mark commit" in note
    assert L.hook({**pre_a, "hook_event_name": "PostToolUse"}) is None  # deduplicated
    got = owners(repo)
    assert got[A] == 2 and got[B] == 2


def test_a_change_made_before_the_edit_call_is_not_the_editors(repo):
    """PreToolUse records whatever changed since the last observation as unknown, so
    the PostToolUse credit covers only what this tool call changed."""
    shell_edit(repo, "line 7\n", "line 7 by a script\n")
    base = {"tool_name": "Edit", "session_id": A, "cwd": str(repo),
            "tool_input": {"file_path": str(repo / "f.txt")}}
    L.hook({**base, "hook_event_name": "PreToolUse"})
    shell_edit(repo, "line 3\n", "line 3 by A\n")  # the edit tool's own change
    L.hook({**base, "hook_event_name": "PostToolUse"})
    got = owners(repo)
    assert got[A] == 2 and got[L.UNKNOWN] == 2


def test_a_shell_delta_is_unknown_never_claimed_by_the_session_that_ran_it(repo):
    """Two sessions' shell calls overlap; the delta seen after mine may be theirs."""
    edit(repo, B, "line 15\n", "line 15 by B\n")
    shell_edit(repo, "line 7\n", "line 7 via B's script\n")
    L.hook({"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": A,
            "cwd": str(repo), "tool_input": {"command": "git status"}})
    got = owners(repo)
    assert got[A] == 0 and got[L.UNKNOWN] == 2 and got[B] == 2


def test_a_read_tool_marks_the_session_live_but_never_attributes(repo, state):
    shell_edit(repo, "line 7\n", "line 7 by someone\n")
    L.hook({"hook_event_name": "PostToolUse", "tool_name": "Read", "session_id": A,
            "cwd": str(repo), "tool_input": {"file_path": str(repo / "f.txt")}})
    assert L.is_live(repo, A)
    assert not L.has_state(repo, "f.txt")
    L.hook({"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": A,
            "cwd": str(repo), "tool_input": {"file_path": str(repo / "f.txt")}})
    assert owners(repo)[A] == 2  # the Edit claims what it sees, as the model says


def test_the_hook_is_silent_without_identity_or_when_switched_off(repo):
    payload = {"hook_event_name": "PostToolUse", "tool_name": "Edit",
               "tool_input": {"file_path": str(repo / "f.txt")}}
    assert L.hook(payload, env={}) is None
    assert L.hook({**payload, "session_id": A}, env={"MASONS_MARK_OFF": "1"}) is None
    assert not L.has_state(repo, "f.txt")


# ── status ───────────────────────────────────────────────────────────────────


def test_status_reports_other_sessions_and_their_open_files_and_writes_nothing(repo, state):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    os.utime(state / "live" / L._digest(A), (time.time() - 3600,) * 2)  # A quiet for 1 h
    before = sorted((p, p.stat().st_mtime) for p in state.rglob("*") if p.is_file())
    out = L.status(repo, B)
    after = sorted((p, p.stat().st_mtime) for p in state.rglob("*") if p.is_file())
    assert before == after, "status must not observe or heartbeat"
    assert "idle, last tool call 60 min ago" in out and "f.txt" in out and "1 file(s)" in out
    assert L.status(repo, A).startswith("No other session")  # self is never listed


def test_status_labels_a_recent_session_working_and_drops_a_quiet_one_without_lines(repo, state):
    L.touch_live(repo, B)
    assert re.search(r"working, last tool call \d+ s ago", L.status(repo, A))
    os.utime(state / "live" / L._digest(B), (time.time() - L.DEFAULT_LIVE_TTL_SECS - 60,) * 2)
    assert L.status(repo, A).startswith("No other session")


def test_session_labels_are_generic_unless_a_transcript_is_found(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MASONS_MARK_LABELS")
    L.session_label.cache_clear()
    assert L.session_label(A) == f"session {A[:8]}"
    proj = tmp_path / ".claude" / "projects" / "some-project"
    proj.mkdir(parents=True)
    (proj / f"{A}.jsonl").write_text(json.dumps({}) + "\n")
    L.session_label.cache_clear()
    assert L.session_label(A) == f"Claude Code session {A[:8]}"
    day = tmp_path / ".codex" / "sessions" / "2030" / "01" / "02"
    day.mkdir(parents=True)
    (day / f"rollout-2030-01-02T03-04-05-{B}.jsonl").write_text("{}\n")
    assert L.session_label(B) == f"Codex session {B[:8]}"
    monkeypatch.setenv("MASONS_MARK_LABELS", "0")
    L.session_label.cache_clear()
    assert L.session_label(A) == f"session {A[:8]}"


@pytest.mark.parametrize("secs, text", [(0, "0 s ago"), (5, "5 s ago"), (59, "59 s ago"),
                                         (60, "1 min ago"), (7199, "119 min ago"), (7200, "2 h ago")])
def test_ages_under_a_minute_read_in_seconds(secs, text):
    # Acceptance run 1 (K07): a 3-second liveness window printed "active 0 min ago".
    assert L._ago(secs) == text
