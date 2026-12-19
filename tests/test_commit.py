"""The commit lane, run through the real CLI in throwaway repos with hooks disabled.

A happy-path test passes on a careless wrapper too, so the cases that matter are:

* the PRIVATE INDEX: a file someone else already staged must neither ride along nor
  block the commit, and stays staged for its owner;
* the REFUSALS, which are the safety argument: no `--push`, no `--amend`, no `-A`, no
  whole-tree path, no empty path list;
* a BLOCKED commit surfaces the hook verbatim, leaves the shared index untouched and
  keeps the message file;
* the SPLIT: two live sessions in one file each commit only their own lines.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from masons_mark import ledger as L

from conftest import A, B, as_session, git, mm

EXIT_OK, EXIT_USAGE, EXIT_STAGE_FAILED, EXIT_COMMIT_FAILED, EXIT_UNSPLITTABLE = 0, 2, 3, 4, 5


def commit(repo: Path, *args: str, env: dict | None = None):
    return mm(repo, "commit", "--repo", str(repo), *args, env=env)


def msg_file(repo: Path, text: str = "feat: a real change\n") -> Path:
    p = repo.parent / "msg.txt"
    p.write_text(text)
    return p


def names(repo: Path, rev: str = "HEAD") -> list[str]:
    return git(repo, "show", "--name-only", "--format=", rev).stdout.split()


def staged(repo: Path) -> list[str]:
    return git(repo, "diff", "--cached", "--name-only").stdout.split()


def test_commits_only_the_named_paths_when_other_work_is_staged(repo):
    (repo / "other.txt").write_text("someone else's work\n")
    (repo / "feature.py").write_text("x = 1\n")
    git(repo, "add", "other.txt")
    result = commit(repo, "--message-file", str(msg_file(repo)), "--", "feature.py")
    assert result.returncode == EXIT_OK, result.stderr
    assert git(repo, "log", "-1", "--format=%s").stdout.strip() == "feat: a real change"
    assert names(repo) == ["feature.py"]
    assert staged(repo) == ["other.txt"], "the unrelated staged path stays staged for its owner"


# ── the refusals ─────────────────────────────────────────────────────────────


def test_push_is_refused_and_says_why(repo):
    result = commit(repo, "-m", "x", "--push", "--", "f.txt")
    assert result.returncode == EXIT_USAGE and "--push is refused" in result.stderr


def test_amend_is_refused(repo):
    result = commit(repo, "-m", "x", "--amend", "--", "f.txt")
    assert result.returncode == EXIT_USAGE and "--amend is refused" in result.stderr


@pytest.mark.parametrize("flag", ["-A", "-a", "--all"])
def test_stage_everything_flags_are_refused(repo, flag):
    result = commit(repo, "-m", "x", flag, "--", "f.txt")
    assert result.returncode == EXIT_USAGE and "SHARED" in result.stderr


@pytest.mark.parametrize("path", [".", "./", ":/", ":/src"])
def test_whole_tree_paths_are_refused(repo, path):
    result = commit(repo, "-m", "x", "--", path)
    assert result.returncode == EXIT_USAGE and "whole tree" in result.stderr


def test_empty_path_list_refuses_rather_than_staging_everything(repo):
    (repo / "other.py").write_text("y = 2\n")
    result = commit(repo, "-m", "x", "--")
    assert result.returncode == EXIT_USAGE and "no paths given" in result.stderr
    assert staged(repo) == []
    assert commit(repo, "-m", "x").returncode == EXIT_USAGE


# ── the private index ────────────────────────────────────────────────────────


def test_a_named_path_already_staged_keeps_its_staged_state(repo):
    """`git rm` stages, so a deletion is in the index before the lane runs."""
    git(repo, "rm", "-q", "f.txt")
    (repo / "feature.py").write_text("x = 1\n")
    result = commit(repo, "-m", "x", "--", "f.txt", "feature.py")
    assert result.returncode == EXIT_OK, result.stderr
    assert sorted(names(repo)) == ["f.txt", "feature.py"]
    assert git(repo, "cat-file", "-e", "HEAD:f.txt").returncode != 0


def test_an_intent_to_add_entry_never_commits_an_empty_file(repo):
    """`git add -N` stages the EMPTY blob; the working content must win, every time."""
    body = "def test_x():\n    assert True\n"
    (repo / "test_new.py").write_text(body)
    git(repo, "add", "-N", "test_new.py")
    first = commit(repo, "-m", "add", "--", "test_new.py")
    assert first.returncode == EXIT_OK, first.stderr
    assert git(repo, "show", "HEAD:test_new.py").stdout == body
    (repo / "test_new.py").write_text(body + "# edited\n")
    second = commit(repo, "-m", "edit", "--", "test_new.py")
    assert second.returncode == EXIT_OK, second.stderr
    assert git(repo, "show", "HEAD:test_new.py").stdout == body + "# edited\n"


def test_a_named_directory_covers_files_beneath_it(repo):
    (repo / "pkg").mkdir()
    (repo / "pkg" / "mod.py").write_text("y = 2\n")
    git(repo, "add", "pkg/mod.py")
    result = commit(repo, "-m", "x", "--", "pkg")
    assert result.returncode == EXIT_OK, result.stderr
    assert names(repo) == ["pkg/mod.py"]


def test_a_moved_then_edited_path_is_committed_as_staged_and_the_lane_says_so(repo):
    """`git mv` stages the pre-edit blob; the lane keeps it (it cannot know you meant
    otherwise) and prints a NOTE, because the working tree still differs."""
    git(repo, "mv", "f.txt", "g.txt")
    (repo / "g.txt").write_text((repo / "g.txt").read_text() + "edited after the move\n")
    result = commit(repo, "-m", "move", "--", "f.txt", "g.txt")
    assert result.returncode == EXIT_OK, result.stderr
    assert "NOTE g.txt" in result.stderr and "git add g.txt" in result.stderr
    (repo / "h.txt").write_text("plain\n")
    clean = commit(repo, "-m", "plain", "--", "h.txt")
    assert clean.returncode == EXIT_OK and "NOTE" not in clean.stderr


# ── message handling ─────────────────────────────────────────────────────────


def test_missing_message_file_refuses_before_touching_the_index(repo):
    (repo / "feature.py").write_text("x = 1\n")
    result = commit(repo, "--message-file", str(repo / "nope.txt"), "--", "feature.py")
    assert result.returncode == EXIT_USAGE and "message file not found" in result.stderr
    assert staged(repo) == []


def test_empty_message_file_refuses(repo):
    empty = repo.parent / "empty.txt"
    empty.write_text("")
    result = commit(repo, "--message-file", str(empty), "--", "f.txt")
    assert result.returncode == EXIT_USAGE and "message file is empty" in result.stderr


def test_no_message_or_both_messages_refuse(repo):
    assert "--message-file" in commit(repo, "--", "f.txt").stderr
    both = commit(repo, "--message-file", str(msg_file(repo)), "-m", "also", "--", "f.txt")
    assert both.returncode == EXIT_USAGE and "not both" in both.stderr


# ── a blocked commit must not be swallowed ───────────────────────────────────


def test_a_blocked_commit_surfaces_the_hook_and_leaves_the_shared_index_alone(repo, tmp_path):
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'REFUSED by the test hook' >&2\nexit 1\n")
    hook.chmod(0o755)
    git(repo, "config", "core.hooksPath", str(hooks))
    (repo / "feature.py").write_text("x = 1\n")
    message = msg_file(repo)
    result = commit(repo, "--message-file", str(message), "--", "feature.py")
    assert result.returncode == EXIT_COMMIT_FAILED
    assert "REFUSED by the test hook" in result.stderr, "hook output must be verbatim"
    assert "shared index is untouched" in result.stderr
    assert staged(repo) == []
    assert message.read_text(), "the message must survive a block"
    assert not list((repo / ".git").glob("masons-mark-index.*")), "no private index left behind"


def test_paths_that_match_nothing_do_not_produce_an_empty_commit(repo):
    result = commit(repo, "-m", "x", "--", "f.txt")
    assert result.returncode == EXIT_STAGE_FAILED and "nothing staged" in result.stderr


# ── ignored paths ────────────────────────────────────────────────────────────


def test_an_ignored_untracked_path_is_skipped_not_fatal(repo):
    (repo / ".gitignore").write_text("/local-*.sh\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore")
    (repo / "code.py").write_text("x = 1\n")
    (repo / "local-run.sh").write_text("echo hi\n")
    out = commit(repo, "-m", "x", "--", "code.py", "local-run.sh")
    assert out.returncode == EXIT_OK, out.stderr
    assert "skipping 'local-run.sh'" in out.stderr
    assert names(repo) == ["code.py"]


def test_only_ignored_paths_is_refused(repo):
    (repo / ".gitignore").write_text("/local-*.sh\n")
    (repo / "local-x.sh").write_text("echo hi\n")
    out = commit(repo, "-m", "x", "--", "local-x.sh")
    assert out.returncode == EXIT_USAGE and "every path given is gitignored" in out.stderr


def test_a_tracked_file_later_ignored_still_commits_its_deletion(repo):
    (repo / "local-old.sh").write_text("echo hi\n")
    git(repo, "add", "local-old.sh")
    git(repo, "commit", "-qm", "tracked")
    (repo / ".gitignore").write_text("/local-*.sh\n")
    (repo / "local-old.sh").unlink()
    out = commit(repo, "-m", "x", "--", ".gitignore", "local-old.sh")
    assert out.returncode == EXIT_OK, out.stderr
    assert sorted(names(repo)) == [".gitignore", "local-old.sh"]


# ── two live sessions in ONE file ────────────────────────────────────────────


@pytest.fixture()
def shared(repo):
    base = "".join(f"row {i}\n" for i in range(1, 13))
    (repo / "shared.py").write_text(base)
    git(repo, "add", "shared.py")
    git(repo, "commit", "-qm", "shared base")

    def edit(session: str, old: str, new: str) -> None:
        L.observe(repo, "shared.py", L.UNKNOWN)
        p = repo / "shared.py"
        p.write_text(p.read_text().replace(old, new))
        L.observe(repo, "shared.py", session)

    edit(B, "row 10\n", "row 10 (B, half done)\n")
    edit(A, "row 2\n", "row 2 (A, finished)\n")
    L.touch_live(repo, A)
    L.touch_live(repo, B)
    return repo


def test_a_shared_file_commits_only_the_committing_sessions_lines(shared):
    repo = shared
    result = commit(repo, "-m", "feat: A", "--", "shared.py", env=as_session(A))
    assert result.returncode == EXIT_OK, result.stderr
    assert "split" in result.stderr
    head = git(repo, "show", "HEAD:shared.py").stdout
    assert "row 2 (A, finished)" in head and "row 10\n" in head
    assert "(B, half done)" not in head
    assert "row 10 (B, half done)" in (repo / "shared.py").read_text(), "B's work stays on disk"
    assert staged(repo) == [], "the shared index moved to the new HEAD: no staged revert"
    assert git(repo, "status", "--porcelain", "--", "shared.py").stdout.startswith(" M")

    later = commit(repo, "-m", "feat: B", "--", "shared.py", env=as_session(B))
    assert later.returncode == EXIT_OK, later.stderr
    assert "row 10 (B, half done)" in git(repo, "show", "HEAD:shared.py").stdout
    assert git(repo, "status", "--porcelain", "--", "shared.py").stdout == ""


def test_unattributed_lines_in_a_shared_file_refuse_until_claimed(shared):
    repo = shared
    p = repo / "shared.py"
    p.write_text(p.read_text().replace("row 6\n", "row 6 (sed)\n"))
    refused = commit(repo, "-m", "x", "--", "shared.py", env=as_session(A))
    assert refused.returncode == EXIT_UNSPLITTABLE and "--claim shared.py" in refused.stderr
    assert git(repo, "log", "-1", "--format=%s").stdout.strip() == "shared base"

    claimed = commit(repo, "-m", "x", "--claim", "shared.py", "--", "shared.py", env=as_session(A))
    assert claimed.returncode == EXIT_OK, claimed.stderr
    head = git(repo, "show", "HEAD:shared.py").stdout
    assert "row 6 (sed)" in head and "(B, half done)" not in head


def test_the_claim_command_is_the_persistent_way_to_own_shell_edits(shared):
    repo = shared
    p = repo / "shared.py"
    p.write_text(p.read_text().replace("row 6\n", "row 6 (sed)\n"))
    out = mm(repo, "claim", "shared.py", env=as_session(A))
    assert out.returncode == 0 and "1 added and 1 removed unattributed line(s)" in out.stdout
    result = commit(repo, "-m", "x", "--", "shared.py", env=as_session(A))
    assert result.returncode == EXIT_OK, result.stderr
    assert "row 6 (sed)" in git(repo, "show", "HEAD:shared.py").stdout


def test_without_an_identity_the_lane_refuses_a_live_sessions_file(shared):
    """An unidentified caller owns nothing. Whole-file staging would ship the live
    session's half-done lines, so the lane refuses (MASONS_MARK_OFF=1 is the explicit
    way to commit whole files)."""
    head = git(shared, "rev-parse", "HEAD").stdout
    result = commit(shared, "-m", "chore: whole file", "--", "shared.py", env=as_session(""))
    assert result.returncode == EXIT_UNSPLITTABLE, result.stderr
    assert "no session identity" in result.stderr
    assert git(shared, "rev-parse", "HEAD").stdout == head


def test_without_an_identity_an_unshared_file_commits_whole(repo):
    (repo / "solo.py").write_text("x = 1\n")
    result = commit(repo, "-m", "solo", "--", "solo.py", env=as_session(""))
    assert result.returncode == EXIT_OK, result.stderr


def test_switching_it_off_stages_whole_files(shared):
    env = {**as_session(A), "MASONS_MARK_OFF": "1"}
    result = commit(shared, "-m", "x", "--", "shared.py", env=env)
    assert result.returncode == EXIT_OK, result.stderr
    assert "(B, half done)" in git(shared, "show", "HEAD:shared.py").stdout
