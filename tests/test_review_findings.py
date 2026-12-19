"""Regression tests for the findings of the first independent review (December 2026).

Each test names the failure it pins. The common thread: when the ledger cannot be sure
what a session's version of a file is, it must refuse, never guess.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from masons_mark import install as I
from masons_mark import ledger as L

from conftest import A, B, as_session, edit, git, shell_edit

EXIT_OK, EXIT_USAGE, EXIT_UNSPLITTABLE, EXIT_LEDGER_ERROR = 0, 2, 5, 6


def lane(repo: Path, session: str, *paths: str, msg: str = "x", cwd: Path | None = None,
         extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    args = ["commit", *extra, "-m", msg, "--", *paths]
    return subprocess.run([sys.executable, "-m", "masons_mark", *args], cwd=cwd or repo,
                          capture_output=True, text=True, timeout=120,
                          env={**os.environ, **as_session(session)})


def write(repo: Path, rel: str, text: str) -> None:
    (repo / rel).write_text(text)


def committed(repo: Path, rel: str = "f.txt") -> str:
    return git(repo, "show", f"HEAD:{rel}").stdout


@pytest.fixture()
def abc(repo):
    write(repo, "f.txt", "a\nb\nc\n")
    git(repo, "commit", "-qam", "abc")
    return repo


# ── 1, 2: a replacement that mixes two sessions' changes is refused ──────────


def test_adjacent_replacements_by_two_sessions_are_refused_not_reordered(abc):
    edit(abc, A, "a\n", "A\n")
    edit(abc, B, "b\n", "B\n")
    L.touch_live(abc, B)
    head = git(abc, "rev-parse", "HEAD").stdout
    out = lane(abc, A, "f.txt")
    assert out.returncode == EXIT_UNSPLITTABLE, out.stderr
    assert "cannot be known" in out.stderr
    assert git(abc, "rev-parse", "HEAD").stdout == head, "nothing was committed"
    assert (abc / "f.txt").read_text() == "A\nB\nc\n", "the working tree is untouched"


def test_a_replacement_partly_rewritten_by_another_session_is_refused(abc):
    edit(abc, A, "b\n", "one\ntwo\n")
    edit(abc, B, "two\n", "TWO\n")
    L.touch_live(abc, B)
    out = lane(abc, A, "f.txt")
    assert out.returncode == EXIT_UNSPLITTABLE, out.stderr


def test_adjacent_pure_insertions_still_split_in_order(abc):
    edit(abc, A, "a\n", "a\nA1\n")
    edit(abc, B, "A1\n", "A1\nB1\n")
    L.touch_live(abc, B)
    out = lane(abc, A, "f.txt")
    assert out.returncode == EXIT_OK, out.stderr
    assert committed(abc) == "a\nA1\nb\nc\n"


def test_separate_hunks_still_split(repo):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    out = lane(repo, A, "f.txt")
    assert out.returncode == EXIT_OK, out.stderr
    assert "line 3 by A" in committed(repo) and "line 15 by B" not in committed(repo)


# ── 3, 4: the shared index ───────────────────────────────────────────────────


def test_hand_staged_version_of_a_shared_file_is_refused_not_overwritten(repo):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    staged = (repo / "f.txt").read_text().replace("line 15 by B\n", "line 15\n")
    blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
                          input=staged.replace("line 3 by A", "line 3 half"), text=True,
                          capture_output=True, check=True).stdout.strip()
    git(repo, "update-index", "--cacheinfo", f"100644,{blob},f.txt")
    out = lane(repo, A, "f.txt")
    assert out.returncode == EXIT_UNSPLITTABLE and "git restore --staged" in out.stderr


def test_staging_the_whole_working_file_does_not_block_the_split(repo):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    git(repo, "add", "f.txt")  # a habit: `git add` before committing
    out = lane(repo, A, "f.txt")
    assert out.returncode == EXIT_OK, out.stderr
    assert "line 15 by B" not in committed(repo)


def test_a_staged_line_stays_owned_after_its_author_restores_the_working_file(repo):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    git(repo, "add", "f.txt")
    write(repo, "f.txt", committed(repo))  # working file back to HEAD; the stage keeps B's line
    assert "line 15 by B" in git(repo, "show", ":f.txt").stdout
    write(repo, "g.txt", "A's file\n")
    L.observe(repo, "g.txt", A)
    git(repo, "add", "g.txt")  # a plain commit now would carry B's staged line too
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED


def test_a_staged_binary_stays_owned_after_its_author_restores_the_working_file(repo):
    (repo / "img.bin").write_bytes(b"\0old")
    git(repo, "add", "img.bin")
    git(repo, "commit", "-qm", "bin")
    (repo / "img.bin").write_bytes(b"\0new by B")
    L.observe(repo, "img.bin", B)
    L.touch_live(repo, B)
    git(repo, "add", "img.bin")
    (repo / "img.bin").write_bytes(b"\0old")  # working copy restored; the stage keeps B's
    owners = {o for v in L.observe(repo, "img.bin", L.UNKNOWN).values() for o in v}
    assert owners == {B}
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED


# ── 5: edit hooks that overlap in time ───────────────────────────────────────


def test_overlapping_edit_hooks_make_both_changes_contested_and_uncommittable(repo):
    full = str(repo / "f.txt")

    def payload(session: str, event: str) -> dict:
        return {"hook_event_name": event, "tool_name": "Edit", "session_id": session,
                "cwd": str(repo), "tool_input": {"file_path": full}}

    L.hook(payload(A, "PreToolUse"))
    L.hook(payload(B, "PreToolUse"))
    shell_edit(repo, "line 3\n", "line 3 by A\n")
    shell_edit(repo, "line 15\n", "line 15 by B\n")
    L.hook(payload(A, "PostToolUse"))
    L.hook(payload(B, "PostToolUse"))
    owners = {o for v in L.observe(repo, "f.txt", L.UNKNOWN).values() for o in v}
    assert owners <= {L.UNKNOWN, L._contested(A, B)}, "neither may be credited with the other's"
    for me in (A, B):  # and neither may commit them without claiming them on purpose
        assert lane(repo, me, "f.txt").returncode == EXIT_UNSPLITTABLE
    assert lane(repo, A, "f.txt", extra=("--claim", "f.txt")).returncode == EXIT_OK


def test_sequential_edit_hooks_are_credited_normally(repo):
    full = str(repo / "f.txt")
    for session, old, new in ((A, "line 3\n", "line 3 by A\n"), (B, "line 15\n", "line 15 by B\n")):
        base = {"tool_name": "Edit", "session_id": session, "cwd": str(repo),
                "tool_input": {"file_path": full}}
        L.hook({**base, "hook_event_name": "PreToolUse"})
        shell_edit(repo, old, new)
        L.hook({**base, "hook_event_name": "PostToolUse"})
    owners = {o for v in L.observe(repo, "f.txt", L.UNKNOWN).values() for o in v}
    assert owners == {A, B}


# ── 6: HEAD moving under the commit ──────────────────────────────────────────


def test_the_guard_refuses_when_head_moved_since_the_private_index_was_built(repo):
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    env = {**os.environ, "MASONS_MARK_EXPECT_HEAD": head}
    assert L.guard_head(repo, env) == 0
    git(repo, "commit", "-q", "--allow-empty", "-m", "someone else")
    assert L.guard_head(repo, env) == L.EXIT_REFUSED
    assert L.guard_staged(repo, "", env) == L.EXIT_REFUSED, "even for an unidentified caller"


# ── 9, 29: paths are literal and resolved like git -C ────────────────────────


@pytest.mark.parametrize("path", ["src/..", ":(exclude)f.txt", ":", "*"])
def test_pathspec_tricks_cannot_widen_the_commit(repo, path):
    (repo / "src").mkdir()
    write(repo, "src/x.txt", "x\n")
    write(repo, "other.txt", "someone else's\n")
    head = git(repo, "rev-parse", "HEAD").stdout
    out = lane(repo, A, path)
    assert out.returncode != EXIT_OK
    assert git(repo, "rev-parse", "HEAD").stdout == head


def test_paths_and_message_files_resolve_from_a_subdirectory(repo):
    (repo / "src").mkdir()
    write(repo, "src/parser.py", "p = 1\n")
    write(repo, "parser.py", "decoy = 1\n")
    (repo / "src" / "msg.txt").write_text("from src\n")
    out = subprocess.run([sys.executable, "-m", "masons_mark", "commit", "-F", "msg.txt", "--",
                          "parser.py"], cwd=repo / "src", capture_output=True, text=True,
                         env={**os.environ, **as_session(A)}, timeout=120)
    assert out.returncode == EXIT_OK, out.stderr
    assert git(repo, "show", "--name-only", "--format=%s", "HEAD").stdout.split() == \
        ["from", "src", "src/parser.py"]


# ── 10: in-progress operations ───────────────────────────────────────────────


def test_a_commit_during_a_merge_is_refused(repo):
    git(repo, "checkout", "-qb", "side")
    write(repo, "f.txt", "side\n")
    git(repo, "commit", "-qam", "side")
    git(repo, "checkout", "-q", "main")
    write(repo, "f.txt", "main\n")
    git(repo, "commit", "-qam", "main")
    git(repo, "merge", "-q", "side")  # conflicts, leaves MERGE_HEAD
    out = lane(repo, A, "f.txt")
    assert out.returncode == EXIT_USAGE and "merge is in progress" in out.stderr


# ── 12, 13: hook snippets and claims ─────────────────────────────────────────


def test_the_lines_to_append_to_an_existing_hook_end_successfully(tmp_path):
    hook = tmp_path / "pre-commit"
    hook.write_text("#!/bin/sh\necho mine\n" + I.hook_lines("pre-commit") + "\n")
    hook.chmod(0o755)
    out = subprocess.run([str(hook)], capture_output=True, text=True,
                         env={"PATH": "/usr/bin:/bin"})
    assert out.returncode == 0, "no masons-mark on PATH must not fail the user's hook"


@pytest.fixture()
def hooked(repo):
    git(repo, "config", "--unset", "core.hooksPath")
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) == 0
    return repo


def test_a_claim_given_to_the_command_reaches_the_installed_guard(hooked):
    edit(hooked, B, "line 15\n", "line 15 by B\n")
    L.touch_live(hooked, B)
    shell_edit(hooked, "line 3\n", "line 3 by sed\n")
    out = lane(hooked, A, "f.txt", extra=("--claim", "f.txt"))
    assert out.returncode == EXIT_OK, out.stderr
    assert "line 3 by sed" in committed(hooked) and "line 15 by B" not in committed(hooked)


# ── 14: the first commit of a repository ─────────────────────────────────────


def test_the_first_commit_leaves_no_staged_reversal(tmp_path):
    r = tmp_path / "fresh"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "T")
    write(r, "app.py", "x = 1\n")
    out = lane(r, A, "app.py")
    assert out.returncode == EXIT_OK, out.stderr
    assert git(r, "status", "--porcelain").stdout == ""


# ── 16: a damaged record ─────────────────────────────────────────────────────


def test_a_corrupt_record_makes_lines_contested_and_blocks_until_claimed(repo, state):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    record = L._record_path(repo, "f.txt")
    record.write_text('{"lines": {"+abc"')  # a write cut short
    shell_edit(repo, "line 3\n", "line 3 by A\n")
    merged = L.observe(repo, "f.txt", A)
    assert {o for v in merged.values() for o in v} == {L.CONTESTED}
    head = git(repo, "rev-parse", "HEAD").stdout
    assert lane(repo, A, "f.txt").returncode == EXIT_UNSPLITTABLE
    assert git(repo, "rev-parse", "HEAD").stdout == head


# ── 17, 18: diff content that looks like diff syntax, and line endings ───────


def test_lines_that_start_like_diff_headers_are_kept(repo):
    write(repo, "q.sql", "select 1;\n-- old note\n++counter;\n")
    git(repo, "add", "q.sql")
    git(repo, "commit", "-qm", "sql")
    write(repo, "q.sql", "select 1;\n")
    hunks, _ = L.worktree_hunks(repo, "q.sql")
    assert [h.minus for h in hunks] == [["-- old note", "++counter;"]]


def test_a_split_keeps_crlf_line_endings(repo):
    git(repo, "config", "core.autocrlf", "false")
    (repo / "w.txt").write_bytes(b"one\r\ntwo\r\nthree\r\nfour\r\n")
    git(repo, "add", "w.txt")
    git(repo, "commit", "-qm", "crlf")
    for session, old, new in ((A, b"one\r\n", b"ONE\r\n"), (B, b"four\r\n", b"FOUR\r\n")):
        L.observe(repo, "w.txt", L.UNKNOWN)
        p = repo / "w.txt"
        p.write_bytes(p.read_bytes().replace(old, new))
        L.observe(repo, "w.txt", session)
    L.touch_live(repo, B)
    out = lane(repo, A, "w.txt")
    assert out.returncode == EXIT_OK, out.stderr
    blob = subprocess.run(["git", "-C", str(repo), "show", "HEAD:w.txt"], capture_output=True).stdout
    assert blob == b"ONE\r\ntwo\r\nthree\r\nfour\r\n"


def test_a_missing_final_newline_refuses_the_split(repo):
    write(repo, "n.txt", "a\nb\nc")
    git(repo, "add", "n.txt")
    git(repo, "commit", "-qm", "no eol")
    edit(repo, A, "a\n", "A\n", rel="n.txt")
    edit(repo, B, "\nc", "\nC", rel="n.txt")
    L.touch_live(repo, B)
    assert lane(repo, A, "n.txt").returncode == EXIT_UNSPLITTABLE


# ── 19: unusual file names ───────────────────────────────────────────────────


def test_a_file_name_with_a_newline_commits_and_resyncs(repo):
    name = "one\ntwo.txt"
    write(repo, name, "x\n")
    out = lane(repo, A, name)
    assert out.returncode == EXIT_OK, out.stderr
    assert git(repo, "status", "--porcelain", "-z").stdout == ""


# ── 20: one identity order ───────────────────────────────────────────────────


def test_an_explicit_session_variable_wins_over_the_payload_id(repo, monkeypatch):
    monkeypatch.setenv("MASONS_MARK_SESSION", "explicit-1")
    base = {"tool_name": "Edit", "session_id": "native-uuid", "cwd": str(repo),
            "tool_input": {"file_path": str(repo / "f.txt")}}
    L.hook({**base, "hook_event_name": "PreToolUse"})
    shell_edit(repo, "line 3\n", "line 3 by A\n")
    L.hook({**base, "hook_event_name": "PostToolUse"})
    owners = {o for v in L.observe(repo, "f.txt", L.UNKNOWN).values() for o in v}
    assert owners == {"explicit-1"}


# ── 21: amend detection ──────────────────────────────────────────────────────


@pytest.mark.parametrize("argv, amend", [
    (["git", "commit", "--amend"], True),
    (["git", "commit", "-m", "--amend"], False),
    (["git", "commit", "--message", "--amend"], False),
    (["git", "commit", "-qm", "--amend"], False),
    (["git", "commit", "-m", "--", "--amend"], True),
    (["git", "commit", "-m", "x", "--", "--amend"], False),
    (["git", "-C", "commit", "commit", "--amen"], True),
    (["git", "-c", "core.x=1", "commit", "-F", "f", "--amend"], True),
    (["git", "commit", "--author", "--amend <a@b>", "-m", "x"], False),
    (["/bin/sh", "/tmp/script", "commit", "--amend"], True),
    (["git", "status", "--amend"], False),
])
def test_amend_detection_skips_option_values(argv, amend):
    assert L.argv_is_amend(argv) is amend


# ── 22, 23: settling the right commit, once ──────────────────────────────────


def test_post_commit_names_the_commit_its_index_built(repo, monkeypatch, tmp_path):
    """Session A's commit is `first`; session B's commit lands before A's post-commit
    hook reads HEAD. The hook must still name A's commit, found by its index's tree."""
    first = git(repo, "rev-parse", "HEAD").stdout.strip()
    idx = str(tmp_path / "idx")
    write(repo, "g.txt", "g\n")
    git(repo, "add", "g.txt")
    git(repo, "commit", "-qm", "other session")
    git(repo, "read-tree", first, env={**os.environ, "GIT_INDEX_FILE": idx})
    monkeypatch.setenv("GIT_INDEX_FILE", idx)
    assert L._committed_sha(repo) != git(repo, "rev-parse", "HEAD").stdout.strip()


def test_a_message_only_amend_does_not_debit_a_peers_identical_line(repo):
    edit(repo, A, "line 3\n", "line 3\n\n")
    git(repo, "add", "f.txt")
    git(repo, "commit", "-qm", "A")
    L.record_commit(repo, A)
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    edit(repo, B, "line 15\n", "line 15\n\n")
    L.touch_live(repo, B)
    git(repo, "commit", "-q", "--amend", "-m", "A, reworded")
    new = git(repo, "rev-parse", "HEAD").stdout.strip()
    L.settle_rewrite(repo, A, "amend", f"{old} {new}\n")
    owners = [o for v in L.observe(repo, "f.txt", L.UNKNOWN).values() for o in v]
    assert owners.count(B) == 1, "B's identical blank line keeps its owner"


# ── 24: no silent whole-file fallback ────────────────────────────────────────


def test_a_ledger_fault_commits_nothing(repo, state):
    edit(repo, A, "line 3\n", "line 3 by A\n")
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    moved = state.parent / "state-real"
    L._ensure_root.cache_clear()
    state.rename(moved)
    state.symlink_to(moved)  # the state directory is now a symlink: refused as unsafe
    head = git(repo, "rev-parse", "HEAD").stdout
    out = lane(repo, A, "f.txt")
    assert out.returncode == EXIT_LEDGER_ERROR, out.stderr
    assert git(repo, "rev-parse", "HEAD").stdout == head


# ── 25, 28: the state directory ──────────────────────────────────────────────


def test_an_existing_override_directory_keeps_its_permissions(repo, tmp_path, monkeypatch):
    shared = tmp_path / "workspace"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    monkeypatch.setenv("MASONS_MARK_STATE_DIR", str(shared))
    L._ensure_root.cache_clear()
    L.touch_live(repo, A)
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755


def test_status_creates_no_state(repo, tmp_path, monkeypatch):
    target = tmp_path / "never-created"
    monkeypatch.setenv("MASONS_MARK_STATE_DIR", str(target))
    L.status(repo, A)
    assert not target.exists()


# ── 26: symlinks ─────────────────────────────────────────────────────────────


def test_a_symlink_is_keyed_by_its_target_name_never_read_through(repo, tmp_path):
    outside = tmp_path / "big.bin"
    outside.write_bytes(b"secret" * 1000)
    (repo / "link").symlink_to(outside)
    keys = L._worktree_keys(repo, "link")
    target_blob = subprocess.run(["git", "-C", str(repo), "hash-object", "--stdin"],
                                 input=str(outside), text=True, capture_output=True).stdout.strip()
    assert list(keys) == ["~" + target_blob[:20]], "keyed by the link text, never the target bytes"


# ── no identity: never whole files over a live session's lines ───────────────


def test_a_commit_without_identity_refuses_a_file_a_live_session_is_editing(repo):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    out = lane(repo, "", "f.txt")
    assert out.returncode == EXIT_UNSPLITTABLE and "no session identity" in out.stderr
    off = subprocess.run([sys.executable, "-m", "masons_mark", "commit", "-m", "x", "--", "f.txt"],
                         cwd=repo, capture_output=True, text=True, timeout=120,
                         env={**os.environ, **as_session(""), "MASONS_MARK_OFF": "1"})
    assert off.returncode == EXIT_OK, off.stderr


# ── Codex: apply_patch payloads name their files in the patch ────────────────


def test_a_codex_apply_patch_payload_is_attributed(repo):
    patch = ("*** Begin Patch\n*** Update File: f.txt\n@@\n-line 3\n+line 3 by codex\n"
             "*** Add File: new.txt\n+hello\n*** End Patch\n")
    base = {"tool_name": "apply_patch", "session_id": "codex-1", "cwd": str(repo),
            "tool_input": {"command": patch}}
    assert L.edited_paths(base["tool_input"]) == ["f.txt", "new.txt"]
    L.hook({**base, "hook_event_name": "PreToolUse"})
    shell_edit(repo, "line 3\n", "line 3 by codex\n")
    write(repo, "new.txt", "hello\n")
    L.hook({**base, "hook_event_name": "PostToolUse"})
    for rel in ("f.txt", "new.txt"):
        owners = {o for v in L.observe(repo, rel, L.UNKNOWN).values() for o in v}
        assert owners == {"codex-1"}, rel
