"""Regression tests for the second independent review (December 2026).

The lesson of that review: recording a line as "unknown" does not make it safe. A line
whose author cannot be known while another live session may have written it is
CONTESTED, and a contested line is never free to commit.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from masons_mark import install as I
from masons_mark import ledger as L
from test_review_findings import EXIT_OK, EXIT_UNSPLITTABLE, committed, lane, write

from conftest import A, B, edit, git, shell_edit


def payload(repo: Path, session: str, event: str, rel: str = "f.txt") -> dict:
    return {"hook_event_name": event, "tool_name": "Edit", "session_id": session,
            "cwd": str(repo), "tool_input": {"file_path": str(repo / rel)}}


# ── N1: a diff.interHunkContext setting must not drop unchanged lines ────────


def test_a_split_is_exact_under_a_nondefault_inter_hunk_context(repo):
    write(repo, "f.txt", "a\nb\nc\nd\ne\nf\ng\nh\n")
    git(repo, "commit", "-qam", "letters")
    git(repo, "config", "diff.interHunkContext", "3")
    edit(repo, A, "a\n", "A\n")
    edit(repo, A, "c\n", "C\n")
    edit(repo, B, "h\n", "H\n")
    L.touch_live(repo, B)
    out = lane(repo, A, "f.txt")
    assert out.returncode == EXIT_OK, out.stderr
    assert committed(repo) == "A\nb\nC\nd\ne\nf\ng\nh\n"


# ── N2: the moment between a private commit and the shared-index update ──────


def test_a_plain_commit_cannot_undo_a_commit_whose_index_update_is_pending(repo):
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    edit(repo, A, "line 3\n", "line 3 by A\n")
    blob = git(repo, "hash-object", "-w", "f.txt").stdout.strip()
    idx = str(repo / ".git" / "private-index")
    env = {**os.environ, "GIT_INDEX_FILE": idx}
    git(repo, "read-tree", "HEAD", env=env)
    git(repo, "update-index", "--cacheinfo", f"100644,{blob},f.txt", env=env)
    tree = git(repo, "write-tree", env=env).stdout.strip()
    L.begin_inflight(repo, old, ["f.txt"], tree=tree)
    new = git(repo, "commit-tree", tree, "-p", old, "-m", "A").stdout.strip()
    git(repo, "update-ref", "HEAD", new)  # committed; the shared index still holds `old`
    write(repo, "g.txt", "B's own file\n")
    git(repo, "add", "g.txt")
    assert L.guard_staged(repo, B) == L.EXIT_REFUSED
    assert L.guard_staged(repo, "") == L.EXIT_REFUSED, "an unidentified committer too"
    assert L.resync_shared_index(repo, old) == 0
    assert L.guard_staged(repo, B) == 0, "once the index has moved, the commit may proceed"
    L.end_inflight(repo)


def test_the_commit_command_leaves_no_in_flight_marker(repo, state):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    assert lane(repo, A, "f.txt").returncode == EXIT_OK
    assert not L._inflight_path(repo).exists()


# ── N3: an observer must not turn another session's open edit into "free" ────


def test_an_edit_in_progress_is_contested_for_observers_and_mine_afterwards(repo):
    L.hook(payload(repo, B, "PreToolUse"))
    shell_edit(repo, "line 15\n", "line 15 by B\n")   # B's tool writes...
    v = L.evaluate(repo, "f.txt", A)                    # ...A looks before B's post-hook
    assert v.contested and v.shared
    out = lane(repo, A, "f.txt")
    assert out.returncode == EXIT_UNSPLITTABLE and "uncertain" in out.stderr, out.stderr
    L.hook(payload(repo, B, "PostToolUse"))             # B's post-hook: the line is B's
    owners = L.observe(repo, "f.txt", L.UNKNOWN)
    assert owners[L.line_key("+", "line 15 by B")] == [B]
    edit(repo, A, "line 3\n", "line 3 by A\n")
    out = lane(repo, A, "f.txt")
    assert out.returncode == EXIT_OK, out.stderr
    assert "line 3 by A" in committed(repo) and "line 15 by B" not in committed(repo)


def test_a_contested_line_frees_up_when_the_other_session_goes_quiet(repo, state):
    L.hook(payload(repo, B, "PreToolUse"))
    shell_edit(repo, "line 15\n", "line 15 by B\n")
    L.observe(repo, "f.txt", L.UNKNOWN)
    old = time.time() - L.DEFAULT_LIVE_TTL_SECS - 60
    os.utime(state / "live" / L._digest(B), (old, old))
    assert lane(repo, A, "f.txt").returncode == EXIT_OK


# ── N4: a file deliberately staged empty ─────────────────────────────────────


def test_a_file_deliberately_staged_empty_commits_empty(repo):
    write(repo, "f.txt", "")
    git(repo, "add", "f.txt")
    write(repo, "f.txt", "unfinished\n")
    out = lane(repo, A, "f.txt")
    assert out.returncode == EXIT_OK, out.stderr
    assert committed(repo) == ""


# ── N5, N6: a failing git read is an error, never "nothing there" ────────────


def test_a_failed_diff_raises_instead_of_reading_as_empty(repo, monkeypatch):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    real = L._git

    def broken(repo_, *args, **kw):
        if args and args[0] == "diff":
            return subprocess.CompletedProcess(args, 128, "", "fatal: injected")
        return real(repo_, *args, **kw)

    monkeypatch.setattr(L, "_git", broken)
    with pytest.raises(L.GitError):
        L.worktree_hunks(repo, "f.txt")
    before = L._record_path(repo, "f.txt").read_text()
    with pytest.raises(L.GitError):
        L.observe(repo, "f.txt", L.UNKNOWN)
    assert L._record_path(repo, "f.txt").read_text() == before, "nothing saved"


def test_a_failed_tree_read_leaves_the_shared_index_untouched(repo, monkeypatch):
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    write(repo, "f.txt", "changed\n")
    git(repo, "commit", "-qam", "next")
    git(repo, "read-tree", old)  # the shared index still at the old commit
    before = (repo / ".git" / "index").read_bytes()
    real = L._git

    def broken(repo_, *args, **kw):
        if args and args[0] == "ls-tree":
            return subprocess.CompletedProcess(args, 128, "", "fatal: injected")
        return real(repo_, *args, **kw)

    monkeypatch.setattr(L, "_git", broken)
    assert L.resync_shared_index(repo, old) == 1
    assert (repo / ".git" / "index").read_bytes() == before


# ── #7: the resync holds git's index lock ────────────────────────────────────


def test_the_resync_waits_for_and_never_overwrites_a_held_index_lock(repo):
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    write(repo, "f.txt", "changed\n")
    git(repo, "commit", "-qam", "next")
    git(repo, "read-tree", old)
    lock = repo / ".git" / "index.lock"
    lock.write_text("someone else's")
    assert L.resync_shared_index(repo, old) == 1
    assert lock.read_text() == "someone else's", "another git command's lock is left alone"
    lock.unlink()
    assert L.resync_shared_index(repo, old) == 0
    assert git(repo, "diff", "--cached", "--quiet").returncode == 0


# ── N7: a tracked file that was empty ────────────────────────────────────────


def test_splitting_a_previously_empty_file_invents_no_line(repo):
    write(repo, "e.txt", "")
    git(repo, "add", "e.txt")
    git(repo, "commit", "-qm", "empty")
    L.observe(repo, "e.txt", L.UNKNOWN)
    write(repo, "e.txt", "A\n")
    L.observe(repo, "e.txt", A)
    write(repo, "e.txt", "A\nB\n")
    L.observe(repo, "e.txt", B)
    L.touch_live(repo, B)
    out = lane(repo, A, "e.txt")
    assert out.returncode == EXIT_OK, out.stderr
    assert committed(repo, "e.txt") == "A\n"


# ── N8: moving a file another live session is editing ────────────────────────


def test_moving_another_sessions_file_cannot_be_committed_while_it_is_live(repo):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    git(repo, "mv", "f.txt", "g.txt")
    L.scan_after_shell(repo, L.UNKNOWN)  # what the edit hook does after a shell call
    head = git(repo, "rev-parse", "HEAD").stdout
    out = lane(repo, A, "f.txt", "g.txt")
    assert out.returncode == EXIT_UNSPLITTABLE and "left with the file" in out.stderr, out.stderr
    assert git(repo, "rev-parse", "HEAD").stdout == head
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED, "a plain commit of the move is refused too"


def test_a_move_seen_only_by_the_commit_command_is_also_refused(repo):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    git(repo, "mv", "f.txt", "g.txt")  # no shell scan ran: the commit lane must see it
    assert lane(repo, A, "f.txt", "g.txt").returncode == EXIT_UNSPLITTABLE


def test_moving_the_file_back_restores_its_owners(repo):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    git(repo, "mv", "f.txt", "g.txt")
    L.observe(repo, "f.txt", L.UNKNOWN)
    git(repo, "mv", "g.txt", "f.txt")
    owners = L.observe(repo, "f.txt", L.UNKNOWN)
    assert owners[L.line_key("+", "line 15 by B")] == [B]


def test_renaming_my_own_file_still_commits(repo):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    git(repo, "mv", "f.txt", "g.txt")
    git(repo, "add", "g.txt")  # `git mv` stages the pre-edit copy; the README says to add it
    L.scan_after_shell(repo, L.UNKNOWN)
    out = lane(repo, A, "f.txt", "g.txt")
    assert out.returncode == EXIT_OK, out.stderr
    assert "line 3 by A" in committed(repo, "g.txt")


# ── N9, N10: uninstall ───────────────────────────────────────────────────────


def test_uninstall_leaves_a_shared_hooks_directory_alone(repo, tmp_path, capsys):
    shared = tmp_path / "shared-hooks"
    git(repo, "config", "core.hooksPath", str(shared))
    assert I.install(repo, force=True, cmd=[sys.executable, "-m", "masons_mark"]) == 0
    assert I.uninstall(repo) == 1
    assert (shared / "pre-commit").exists()
    assert I.uninstall(repo, force=True) == 0
    assert not (shared / "pre-commit").exists()


def test_the_state_override_gets_its_own_subdirectory(repo, tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("unrelated\n")
    monkeypatch.setenv("MASONS_MARK_STATE_DIR", str(workspace))
    L._ensure_root.cache_clear()
    L.touch_live(repo, A)
    assert (workspace / "masons-mark" / "live").is_dir()
    I.uninstall(repo, force=True)
    said = capsys.readouterr().out
    assert str(workspace / "masons-mark") in said and f"{workspace};" not in said


# ── #12: lines appended to a hook that runs under `set -e` ───────────────────


def test_the_appended_hook_lines_survive_set_e_without_masons_mark(tmp_path):
    hook = tmp_path / "pre-commit"
    hook.write_text("#!/bin/sh\nset -e\n" + I.hook_lines("pre-commit") + "\necho reached\n")
    hook.chmod(0o755)
    out = subprocess.run([str(hook)], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert out.returncode == 0 and "reached" in out.stdout, out.stderr


# ── #13, #29: claims reach the guard unchanged and resolve like paths ────────


@pytest.fixture()
def hooked(repo):
    git(repo, "config", "--unset", "core.hooksPath")
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) == 0
    return repo


def test_a_claimed_file_name_with_a_comma_and_spaces_survives(hooked):
    rel = "a, b .txt"
    write(hooked, rel, "base\nmore\n")
    git(hooked, "add", rel)
    git(hooked, "commit", "-qm", "odd name")
    L.observe(hooked, rel, L.UNKNOWN)
    write(hooked, rel, "base\nmore\nby B\n")
    L.observe(hooked, rel, B)
    L.touch_live(hooked, B)
    write(hooked, rel, "by sed\nbase\nmore\nby B\n")  # an unattributed shell edit
    out = lane(hooked, A, rel, extra=("--claim", rel))
    assert out.returncode == EXIT_OK, out.stderr
    assert committed(hooked, rel) == "by sed\nbase\nmore\n"


def test_a_claim_given_from_a_subdirectory_matches_its_path(hooked):
    (hooked / "src").mkdir()
    write(hooked, "src/x.txt", "one\ntwo\nthree\n")
    git(hooked, "add", "src/x.txt")
    git(hooked, "commit", "-qm", "x")
    L.observe(hooked, "src/x.txt", L.UNKNOWN)
    write(hooked, "src/x.txt", "one\ntwo\nthree\nby B\n")
    L.observe(hooked, "src/x.txt", B)
    L.touch_live(hooked, B)
    write(hooked, "src/x.txt", "by sed\none\ntwo\nthree\nby B\n")
    out = lane(hooked, A, "x.txt", extra=("--claim", "x.txt"), cwd=hooked / "src")
    assert out.returncode == EXIT_OK, out.stderr
    assert committed(hooked, "src/x.txt") == "by sed\none\ntwo\nthree\n"


# ── #21: an empty argument before --amend ────────────────────────────────────


def test_an_empty_message_argument_does_not_hide_an_amend(tmp_path):
    script = tmp_path / "argv.sh"
    script.write_text("#!/bin/sh\nsleep 5\n")
    script.chmod(0o755)
    if not Path("/proc/self/cmdline").exists():
        pytest.skip("reads /proc")
    proc = subprocess.Popen([str(script), "commit", "-m", "", "--amend", "--allow-empty-message"])
    try:
        time.sleep(0.3)
        assert L.parent_is_amend(proc.pid)
    finally:
        proc.kill()
        proc.wait()


# ── #28: status says when it could not look ──────────────────────────────────


def test_status_reports_a_failed_git_read_instead_of_all_clear(repo, monkeypatch):
    real = L._git

    def broken(repo_, *args, **kw):
        if args and args[0] == "status":
            return subprocess.CompletedProcess(args, 128, "", "fatal: injected")
        return real(repo_, *args, **kw)

    monkeypatch.setattr(L, "_git", broken)
    assert L.status(repo, A).startswith("Could not read the working tree")


# ── #20: the hook and the shell disagree about who this session is ───────────


def test_the_hook_says_once_when_the_shell_exports_another_identity(repo):
    env = {"CLAUDE_CODE_SESSION_ID": "parent-session"}
    L.hook(payload(repo, "child-session", "PreToolUse"), env=env)
    shell_edit(repo, "line 3\n", "line 3 by child\n")
    first = L.hook(payload(repo, "child-session", "PostToolUse"), env=env) or ""
    assert "MASONS_MARK_SESSION=child-session" in first
    L.hook(payload(repo, "child-session", "PreToolUse"), env=env)
    again = L.hook(payload(repo, "child-session", "PostToolUse"), env=env) or ""
    assert "MASONS_MARK_SESSION" not in again


# ══ Round three (December 2026) ═════════════════════════════════════════════


def _land_without_resync(repo: Path, rel: str = "f.txt") -> str:
    """Commit `rel` as the commit command does, but stop before the shared index moves."""
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    blob = git(repo, "hash-object", "-w", rel).stdout.strip()
    env = {**os.environ, "GIT_INDEX_FILE": str(repo / ".git" / "private-index")}
    git(repo, "read-tree", "HEAD", env=env)
    git(repo, "update-index", "--cacheinfo", f"100644,{blob},{rel}", env=env)
    tree = git(repo, "write-tree", env=env).stdout.strip()
    L.begin_inflight(repo, old, [rel], tree=tree)
    git(repo, "update-ref", "HEAD", git(repo, "commit-tree", tree, "-p", old, "-m", "A").stdout.strip())
    return old


def test_an_unfinished_update_is_repaired_before_the_next_commit_not_overwritten(repo, state):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    _land_without_resync(repo)
    write(repo, "g.txt", "B's file\n")
    out = lane(repo, B, "g.txt")  # the next commit finishes A's update first
    assert out.returncode == EXIT_OK, out.stderr
    assert not L._inflight_path(repo).exists()
    assert git(repo, "diff", "--cached", "--quiet").returncode == 0, "no staged undo is left"
    assert "line 3 by A" in committed(repo)


def test_a_second_marker_is_refused_while_one_is_unresolved(repo):
    head_tree = git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    L.begin_inflight(repo, git(repo, "rev-parse", "HEAD").stdout.strip(), ["f.txt"], tree=head_tree)
    with pytest.raises(RuntimeError):
        L.begin_inflight(repo, "x", ["g.txt"], tree=head_tree)


def test_repair_finishes_an_interrupted_update(repo, state):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    _land_without_resync(repo)
    data = json.loads(L._inflight_path(repo).read_text())
    data["pid"] = 999999999  # that commit command has died
    L._inflight_path(repo).write_text(json.dumps(data))
    out = subprocess.run([sys.executable, "-m", "masons_mark", "repair"], cwd=repo,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert git(repo, "diff", "--cached", "--quiet").returncode == 0
    assert not L._inflight_path(repo).exists()


def test_an_incomplete_index_write_never_replaces_the_index(repo, monkeypatch):
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    write(repo, "f.txt", "changed\n")
    git(repo, "commit", "-qam", "next")
    git(repo, "read-tree", old)
    before = (repo / ".git" / "index").read_bytes()
    monkeypatch.setattr(L.os.path, "getsize", lambda _p: 1)  # as if the write fell short
    assert L.resync_shared_index(repo, old) == 1
    assert (repo / ".git" / "index").read_bytes() == before
    assert not (repo / ".git" / "index.lock").exists()


def test_a_failure_after_the_commit_keeps_the_marker_and_says_the_commit_exists(repo, state,
                                                                                monkeypatch):
    from masons_mark import commit as C
    edit(repo, A, "line 3\n", "line 3 by A\n")
    monkeypatch.setenv("MASONS_MARK_SESSION", A)

    def boom(*_a, **_k):
        raise subprocess.TimeoutExpired("git", 30)

    monkeypatch.setattr(L, "resync_shared_index", boom)
    code = C.run(["-m", "x", "--repo", str(repo), "--", "f.txt"])
    assert code == EXIT_OK
    assert "line 3 by A" in committed(repo)
    assert L._inflight_path(repo).exists(), "kept, so the undo stays guarded"


def test_moving_a_file_with_contested_lines_keeps_them_contested(repo):
    L.hook(payload(repo, A, "PreToolUse"))
    L.hook(payload(repo, B, "PreToolUse"))
    shell_edit(repo, "line 3\n", "line 3 by A\n")
    L.hook(payload(repo, A, "PostToolUse"))
    L.hook(payload(repo, B, "PostToolUse"))
    git(repo, "mv", "f.txt", "g.txt")
    L.scan_after_shell(repo, L.UNKNOWN)
    assert lane(repo, A, "f.txt", "g.txt").returncode == EXIT_UNSPLITTABLE


def test_an_unidentified_commit_of_a_move_is_refused_too(repo):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    git(repo, "mv", "f.txt", "g.txt")
    out = lane(repo, "", "f.txt", "g.txt")
    assert out.returncode == EXIT_UNSPLITTABLE and "no session identity" in out.stderr


@pytest.mark.parametrize("bad", ["!bob", "a,b", "?", " ", "x y"])
def test_session_ids_that_look_like_ledger_markers_are_no_identity(bad):
    assert L.current_session({"MASONS_MARK_SESSION": bad}) == ""


def test_a_staged_occurrence_is_refused_when_the_same_text_is_also_contested(repo):
    edit(repo, A, "line 3\n", "line 3\n}\n")
    L.hook(payload(repo, A, "PreToolUse"))
    L.hook(payload(repo, B, "PreToolUse"))
    shell_edit(repo, "line 15\n", "line 15\n}\n")
    L.hook(payload(repo, A, "PostToolUse"))
    L.hook(payload(repo, B, "PostToolUse"))
    # Stage only the second, contested `}` (as `git add -p` could): one staged copy,
    # and A does own one `}`, so a count alone would let it through.
    staged = committed(repo).replace("line 15\n", "line 15\n}\n")
    blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
                          input=staged, text=True, capture_output=True).stdout.strip()
    git(repo, "update-index", "--cacheinfo", f"100644,{blob},f.txt")
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED


@pytest.mark.parametrize("damage", ["", "  \n", "{}", '{"lines": []}'])
def test_an_empty_or_shapeless_record_is_damaged_not_empty(repo, damage):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L._record_path(repo, "f.txt").write_text(damage)
    owners = {o for v in L.observe(repo, "f.txt", L.UNKNOWN).values() for o in v}
    assert owners == {L.CONTESTED}


def test_a_line_seen_only_staged_during_another_edit_is_contested(repo):
    L.hook(payload(repo, B, "PreToolUse"))
    shell_edit(repo, "line 15\n", "line 15 by B\n")
    git(repo, "add", "f.txt")
    write(repo, "f.txt", committed(repo))  # only the stage holds B's line now
    owners = L.observe(repo, "f.txt", L.UNKNOWN)
    assert owners[L.line_key("+", "line 15 by B")] == [L._contested(B)]


def test_an_unrelated_directory_named_masons_mark_is_never_taken_over(repo, tmp_path,
                                                                     monkeypatch):
    base = tmp_path / "work"
    (base / "masons-mark").mkdir(parents=True)
    (base / "masons-mark" / "thesis.tex").write_text("mine\n")
    monkeypatch.setenv("MASONS_MARK_STATE_DIR", str(base))
    L._ensure_root.cache_clear()
    with pytest.raises(RuntimeError, match="did not write"):
        L.state_dir(repo)


def test_a_failed_head_read_raises_instead_of_reading_as_unborn(repo, monkeypatch):
    real = L._git

    def broken(repo_, *args, **kw):
        if args[:2] in (("rev-parse", "--verify"), ("symbolic-ref", "-q")):
            return subprocess.CompletedProcess(args, 128, "", "fatal: injected")
        return real(repo_, *args, **kw)

    monkeypatch.setattr(L, "_git", broken)
    with pytest.raises(L.GitError):
        L.head_sha(repo)
