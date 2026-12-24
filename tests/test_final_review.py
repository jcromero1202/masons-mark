"""Regression tests for the final independent review before 0.1.1 (21 December 2026).

Each section names the finding it pins. Every test was written red against 0.1.0 first.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from masons_mark import ledger as L

from conftest import BASE, A, B, as_session, edit, git, mm

SUBCOMMANDS = ("commit", "status", "claim", "repair", "install", "uninstall", "hook", "message-hook",
               "guard-staged", "guard-amend", "settle", "settle-rewrite")


def _snapshot(repo: Path, state: Path) -> dict:
    """Every file Mason's Mark could write: its state, the hooks and the index."""
    out = {}
    for root in (state, repo / ".git" / "hooks", repo / ".git" / "masons-mark"):
        if root.exists():
            for p in sorted(root.rglob("*")):
                if p.is_file():
                    out[str(p)] = p.read_bytes()
    index = repo / ".git" / "index"
    out["index"] = index.read_bytes() if index.exists() else b""
    return out


# ── Finding 5: asking for help must never act ─────────────────────────────────────────────

@pytest.mark.parametrize("cmd", SUBCOMMANDS)
@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_every_command_answers_help_with_its_own_usage_and_changes_nothing(repo, state, cmd, flag):
    edit(repo, A, "line 3\n", "line 3 changed\n")
    before = _snapshot(repo, state)
    out = mm(repo, cmd, flag, env=as_session(B), stdin='{"session_id": "x"}')
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith(f"usage: masons-mark {cmd}"), out.stdout
    assert _snapshot(repo, state) == before


def test_settle_help_does_not_record_the_caller_as_the_owner_of_head(repo, state):
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    mm(repo, "settle", "--help", env=as_session(B))
    assert L.commit_owner(repo, head) == ""


@pytest.mark.parametrize("args", [
    ("status", "extra"), ("status", "--bogus"), ("repair", "now"), ("guard-staged", "x"),
    ("hook", "--bogus"), ("claim", "--bogus", "f.txt"), ("install", "--forse"),
    ("settle", "--parent-pid"), ("settle", "--parent-pid", "abc"), ("settle", "--parent-pid", "0"),
    ("guard-amend", "--parent-pid", "-5"), ("settle", "stray"),
    ("settle-rewrite",), ("settle-rewrite", "squash"), ("settle-rewrite", "amend", "extra"),
])
def test_unknown_options_and_operands_exit_2_and_change_nothing(repo, state, args):
    before = _snapshot(repo, state)
    out = mm(repo, *args, env=as_session(A), stdin="")
    assert out.returncode == 2, (args, out.stdout, out.stderr)
    assert _snapshot(repo, state) == before


def test_adopt_is_not_a_command_and_says_where_adoption_lives(repo):
    out = mm(repo, "adopt", env=as_session(A))
    assert out.returncode == 2
    assert "MASONS_MARK_ADOPT" in out.stderr


@pytest.mark.parametrize("bad", ["missing.txt", "sub", ".git/config", "../outside.txt"])
def test_claim_refuses_a_path_it_cannot_claim_and_claims_nothing(repo, state, bad):
    (repo / "sub").mkdir()
    (repo / "sub" / "x.txt").write_text("x\n")
    (repo / "f.txt").write_text((repo / "f.txt").read_text() + "shell line\n")
    out = mm(repo, "claim", "f.txt", bad, env=as_session(A))
    assert out.returncode == 2, out.stdout
    assert "f.txt" not in out.stdout                     # validated first: the good path is not claimed
    assert L.claim(repo, "f.txt", B) == (1, 0)           # still unattributed


def test_claim_takes_a_tracked_deletion_an_untracked_file_and_a_dash_name_after_double_dash(repo):
    git(repo, "rm", "-q", "--cached", "f.txt")
    (repo / "f.txt").unlink()
    (repo / "-new.txt").write_text("a\nb\n")
    out = mm(repo, "claim", "--", "f.txt", "-new.txt", env=as_session(A))
    assert out.returncode == 0, out.stderr
    assert "f.txt" in out.stdout and "-new.txt" in out.stdout


# ── Finding 6: rewrite input is validated before it becomes a path ─────────────────────────

def test_settle_rewrite_never_writes_outside_the_state_directory(repo, tmp_path):
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    target = tmp_path / "victim.txt"
    target.write_text("keep me\n")
    out = mm(repo, "settle-rewrite", "amend", env=as_session(A), stdin=f"{head} {target}\n")
    assert out.returncode == 0                          # a hook never blocks
    assert target.read_text() == "keep me\n"
    assert "not a commit" in out.stderr


@pytest.mark.parametrize("pair", ["{head} deadbeef", "{head} {head}x", "zz {head}",
                                  "{head} 0000000000000000000000000000000000000000"])
def test_settle_rewrite_records_nothing_for_a_malformed_or_unknown_pair(repo, state, pair):
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    before = _snapshot(repo, state)
    mm(repo, "settle-rewrite", "amend", env=as_session(A), stdin=pair.format(head=head) + "\n")
    assert _snapshot(repo, state) == before


def test_settle_rewrite_still_settles_a_real_amendment(repo):
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "commit", "-q", "--amend", "-m", "amended")
    new = git(repo, "rev-parse", "HEAD").stdout.strip()
    mm(repo, "settle-rewrite", "amend", env=as_session(A), stdin=f"{old} {new}\n")
    assert L.commit_owner(repo, new) == A


def test_a_path_shaped_commit_id_is_not_read_as_a_file(repo, tmp_path):
    (tmp_path / "owner").write_text(A + "\n")
    assert L.commit_owner(repo, str(tmp_path / "owner")) == ""
    assert L.commit_owner(repo, "../../owner") == ""


# ── Finding 2: an unresolved conflict is never committed as ordinary content ──────────────

def _stash_conflict(repo: Path) -> None:
    """A conflicting `git stash pop`: unmerged index entries and no operation marker."""
    (repo / "f.txt").write_text(BASE_CONFLICT_MINE)
    assert git(repo, "stash", "-q").returncode == 0
    (repo / "f.txt").write_text(BASE_CONFLICT_THEIRS)
    git(repo, "commit", "-qam", "theirs")
    assert git(repo, "stash", "pop").returncode != 0
    assert git(repo, "ls-files", "-u").stdout.strip()            # unmerged, stages 1-3
    assert not (repo / ".git" / "MERGE_HEAD").exists()


BASE_CONFLICT_MINE = "".join(f"line {i}\n" for i in range(1, 21)).replace("line 5\n", "mine\n")
BASE_CONFLICT_THEIRS = "".join(f"line {i}\n" for i in range(1, 21)).replace("line 5\n", "theirs\n")


def test_a_commit_during_an_unresolved_stash_conflict_is_refused(repo):
    _stash_conflict(repo)
    head = git(repo, "rev-parse", "HEAD").stdout
    out = mm(repo, "commit", "-m", "x", "--", "f.txt", env=as_session(A))
    assert out.returncode == 2, out.stdout + out.stderr
    assert "conflict" in out.stderr
    assert git(repo, "rev-parse", "HEAD").stdout == head


def test_shared_staging_is_copied_only_from_a_single_resolved_entry(repo):
    _stash_conflict(repo)
    with pytest.raises(L.UnmergedEntry):
        L.resolved_entry(repo, "f.txt", dict(os.environ))


# ── Finding 4: a claim never takes a known live peer's lines ──────────────────────────────

def _move_with_peer_line(repo: Path) -> None:
    edit(repo, B, "line 15\n", "line 15\nadded by B\n")      # a pure insertion: nothing stays in f.txt
    L.touch_live(repo, B)
    git(repo, "mv", "f.txt", "g.txt")
    git(repo, "add", "g.txt")
    L.scan_after_shell(repo, L.UNKNOWN)


def test_claiming_a_moved_file_does_not_take_a_live_peers_line(repo):
    _move_with_peer_line(repo)
    head = git(repo, "rev-parse", "HEAD").stdout
    out = mm(repo, "commit", "-m", "move", "--claim", "f.txt", "--", "f.txt", "g.txt",
             env=as_session(A))
    assert out.returncode == 5, out.stdout + out.stderr
    assert git(repo, "rev-parse", "HEAD").stdout == head


def test_adopting_the_peer_on_purpose_still_commits_the_move(repo):
    _move_with_peer_line(repo)
    out = mm(repo, "commit", "-m", "move", "--", "f.txt", "g.txt",
             env={**as_session(A), "MASONS_MARK_ADOPT": B[:8]})
    assert out.returncode == 0, out.stdout + out.stderr
    assert "added by B" in git(repo, "show", "HEAD:g.txt").stdout


# ── Finding 1: identical lines from two sessions never silently change owners ─────────────

def _two_braces(repo: Path) -> None:
    edit(repo, A, "line 3\n", "line 3\n}\n")
    edit(repo, B, "line 17\n", "line 17\n}\n")
    L.touch_live(repo, A)
    L.touch_live(repo, B)


def test_when_one_of_two_identical_lines_goes_the_survivor_is_contested_not_given_to_the_oldest(repo):
    _two_braces(repo)
    edit(repo, A, "line 3\n}\n", "line 3\n")              # A removes its own brace
    owners = L.observe(repo, "f.txt", L.UNKNOWN)[L.line_key("+", "}")]
    assert owners != [A] and all(o.startswith(L.CONTESTED) for o in owners), owners
    mm(repo, "commit", "-m", "x", "--", "f.txt", env=as_session(A))
    assert "}" not in git(repo, "show", "HEAD:f.txt").stdout.split("\n")   # B's brace stays B's


def test_a_plain_commit_staging_only_the_peers_copy_of_a_shared_line_is_refused(repo):
    _two_braces(repo)
    text = BASE.replace("line 17\n", "line 17\n}\n")      # only B's occurrence staged
    path = repo / "staged.tmp"
    path.write_text(text)
    sha = git(repo, "hash-object", "-w", str(path)).stdout.strip()
    path.unlink()
    git(repo, "update-index", "--cacheinfo", f"100644,{sha},f.txt")
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED


def test_one_sessions_own_repeated_lines_still_commit(repo):
    edit(repo, A, "line 3\n", "line 3\n}\n")
    edit(repo, A, "line 17\n", "line 17\n}\n")
    edit(repo, A, "line 3\n}\n", "line 3\n")
    L.touch_live(repo, B)
    out = mm(repo, "commit", "-m", "x", "--", "f.txt", env=as_session(A))
    assert out.returncode == 0, out.stderr
    assert "line 17\n}\n" in git(repo, "show", "HEAD:f.txt").stdout


# ── Finding 3: recovery belongs to one worktree and to one proven commit ──────────────────

def _private_commit(repo: Path, old: str, rel: str = "f.txt") -> str:
    """Commit `rel` through a private index, leaving the shared index at `old`."""
    blob = git(repo, "hash-object", "-w", rel).stdout.strip()
    env = {**os.environ, "GIT_INDEX_FILE": str(repo / ".git" / "private-index")}
    git(repo, "read-tree", old, env=env)
    git(repo, "update-index", "--cacheinfo", f"100644,{blob},{rel}", env=env)
    tree = git(repo, "write-tree", env=env).stdout.strip()
    new = git(repo, "commit-tree", tree, "-p", old, "-m", "A").stdout.strip()
    git(repo, "update-ref", "HEAD", new)
    return tree


def test_repair_in_another_worktree_leaves_this_worktrees_marker_and_index_alone(repo, tmp_path):
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    other = tmp_path / "other"
    git(repo, "worktree", "add", "-q", "-b", "other", str(other), old)
    (other / "f.txt").write_text(BASE + "staged in other\n")
    git(other, "add", "f.txt")
    staged_before = git(other, "diff", "--cached").stdout
    edit(repo, A, "line 3\n", "line 3 by A\n")
    L.begin_inflight(repo, old, ["f.txt"], tree=_private_commit(repo, old))
    out = mm(other, "repair", env=as_session(B))
    assert out.returncode == 0, out.stderr
    assert git(other, "diff", "--cached").stdout == staged_before     # the other index untouched
    assert L._read_inflight(repo) is not None                          # this worktree still guarded


def test_an_unreadable_marker_is_kept_and_repair_says_so(repo):
    L.begin_inflight(repo, git(repo, "rev-parse", "HEAD").stdout.strip(), ["f.txt"],
                     tree=git(repo, "rev-parse", "HEAD^{tree}").stdout.strip())
    marker = L._inflight_path(repo)
    marker.write_text("{not json")
    out = mm(repo, "repair", env=as_session(A))
    assert out.returncode == 1
    assert marker.exists() and "is damaged or incomplete" in out.stderr


def _interrupted(repo: Path) -> str:
    """A commit made through a private index whose shared-index update never ran."""
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    edit(repo, A, "line 3\n", "line 3 by A\n")
    tree = _private_commit(repo, old)
    L.begin_inflight(repo, old, ["f.txt"], tree=tree)
    return old


def test_a_later_commit_on_top_does_not_wedge_repair(repo):
    _interrupted(repo)
    (repo / "g.txt").write_text("later\n")
    git(repo, "add", "g.txt")
    git(repo, "commit", "-qm", "someone else's file", "--", "g.txt")   # keeps HEAD's f.txt
    out = mm(repo, "repair", env=as_session(A))
    assert out.returncode == 0, out.stdout + out.stderr
    assert git(repo, "diff", "--cached", "--quiet").returncode == 0
    assert L._read_inflight(repo) is None


def test_a_later_commit_that_undid_the_change_is_reported_not_reapplied(repo):
    _interrupted(repo)
    (repo / "g.txt").write_text("later\n")
    git(repo, "add", "g.txt")
    git(repo, "commit", "-qm", "whole stale index")                     # reverts f.txt
    index_before = (repo / ".git" / "index").read_bytes()
    out = mm(repo, "repair", env=as_session(A))
    assert out.returncode == 0, out.stdout + out.stderr
    assert (repo / ".git" / "index").read_bytes() == index_before
    assert "undid" in out.stderr and "f.txt" in out.stderr
    assert L._read_inflight(repo) is None


def test_repair_will_not_resync_when_the_interrupted_commit_is_not_in_history(repo):
    old = _interrupted(repo)
    tree = git(repo, "rev-parse", f"{old}^{{tree}}").stdout.strip()
    other = git(repo, "commit-tree", tree, "-p", old, "-m", "elsewhere").stdout.strip()
    git(repo, "update-ref", "HEAD", other)                                # the commit is gone
    index_before = (repo / ".git" / "index").read_bytes()
    out = mm(repo, "repair", env=as_session(A))
    assert out.returncode == 1, out.stdout + out.stderr
    assert (repo / ".git" / "index").read_bytes() == index_before
    assert L._read_inflight(repo) is not None


def test_a_marker_left_by_0_1_0_still_guards_and_is_finished_in_the_main_worktree(repo, state):
    import json
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    edit(repo, A, "line 3\n", "line 3 by A\n")
    L.state_dir(repo)
    legacy = state / "inflight.json"
    legacy.write_text(json.dumps({"id": "x", "pid": 999999999, "old": old, "paths": ["f.txt"]}))
    with pytest.raises(RuntimeError):
        L.begin_inflight(repo, old, ["f.txt"], tree=git(repo, "rev-parse", "HEAD^{tree}").stdout.strip())  # still unresolved
    _private_commit(repo, old)
    assert mm(repo, "repair", env=as_session(A)).returncode == 0
    assert not legacy.exists()
    assert git(repo, "diff", "--cached", "--quiet").returncode == 0


# ── Finding 7: a concurrent commit is never reported as yours ─────────────────────────────

def test_a_failure_while_another_commit_lands_is_reported_as_unknown_not_as_success(repo, monkeypatch, capsys):
    from masons_mark import commit as C
    edit(repo, A, "line 3\n", "line 3 by A\n")
    monkeypatch.setenv("MASONS_MARK_SESSION", A)

    def someone_else_commits_then_we_fail(repo_, *_a, **_k):
        env = {**os.environ, "GIT_INDEX_FILE": str(repo_ / ".git" / "other-index")}
        git(repo_, "read-tree", "HEAD", env=env)
        (repo_ / "other.txt").write_text("theirs\n")
        git(repo_, "update-index", "--add", "other.txt", env=env)
        tree = git(repo_, "write-tree", env=env).stdout.strip()
        new = git(repo_, "commit-tree", tree, "-p", "HEAD", "-m", "B").stdout.strip()
        git(repo_, "update-ref", "HEAD", new)
        raise OSError("disk went away")

    monkeypatch.setattr(C, "_commit_and_resync", someone_else_commits_then_we_fail)
    code = C.run(["-m", "x", "--repo", str(repo), "--", "f.txt"])
    err = capsys.readouterr().err
    assert code == C.EXIT_INDETERMINATE, err
    assert "WAS made" not in err and "cannot tell" in err


# ── Finding 8: a hook you edited is never overwritten or deleted ──────────────────────────

def _installed(repo: Path) -> Path:
    from masons_mark import install as I
    git(repo, "config", "--unset", "core.hooksPath")
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) == 0
    return repo / ".git" / "hooks"


def test_reinstall_keeps_a_local_check_added_to_the_shim(repo):
    from masons_mark import install as I
    hook = _installed(repo) / "pre-commit"
    hook.write_text(hook.read_text().replace("exit 0\n", "./scripts/my_check.sh || exit 1\nexit 0\n"))
    edited = hook.read_text()
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) == 1
    assert hook.read_text() == edited
    assert I.install(repo, force=True, cmd=[sys.executable, "-m", "masons_mark"]) == 0
    assert (hook.parent / ("pre-commit" + I.MODIFIED_SUFFIX)).read_text() == edited
    assert I._state(hook) == "ours"


def test_uninstall_leaves_an_edited_shim_and_says_so(repo, capsys):
    from masons_mark import install as I
    hook = _installed(repo) / "post-commit"
    hook.write_text(hook.read_text() + "echo mine\n")
    assert I.uninstall(repo) == 1
    assert hook.exists() and "echo mine" in hook.read_text()
    said = capsys.readouterr()
    assert "edited" in said.err
    assert "`masons-mark hook` and `masons-mark message-hook` entries" in said.out


def test_a_0_1_0_shim_is_never_judged_and_uninstall_sets_it_aside(repo):
    # Second re-review, finding 5: whether a 0.1.0 shim was edited cannot be proven, so
    # every one is kept byte for byte under its own name.
    from masons_mark import install as I
    hooks = _installed(repo)
    for name in I.HOOKS:   # rewrite each as 0.1.0 wrote it: no digest line
        path = hooks / name
        path.write_text("".join(ln for ln in path.read_text().splitlines(True)
                                if not ln.startswith(I.DIGEST_PREFIX)))
        assert I._state(path) == "legacy"
    (hooks / "post-rewrite").write_text((hooks / "post-rewrite").read_text() + "echo mine\n")
    edited = (hooks / "post-rewrite").read_text()
    assert I._state(hooks / "post-rewrite") == "legacy"
    assert I.uninstall(repo) == 0
    for name in I.HOOKS:
        assert not (hooks / name).exists()
        assert (hooks / (name + I.LEGACY_SUFFIX)).exists()
    assert (hooks / ("post-rewrite" + I.LEGACY_SUFFIX)).read_text() == edited


# ── Finding 9: a replacement reads as one added and one removed line, everywhere ──────────

def test_a_quiet_sessions_contested_replacement_counts_its_removal(repo, state):
    import time

    from test_round_two import payload

    from conftest import shell_edit
    L.hook(payload(repo, B, "PreToolUse"))
    shell_edit(repo, "line 15\n", "line 15 by B\n")
    L.observe(repo, "f.txt", L.UNKNOWN)
    old = time.time() - L.DEFAULT_LIVE_TTL_SECS - 60
    os.utime(state / "live" / L._digest(B), (old, old))
    v = L.evaluate(repo, "f.txt", A)
    assert v.auto_adopted == {B: 2} and v.removed == {B: 1}
    assert L.count_lines(2, v.removed[B]) == "1 added and 1 removed line(s)"


def test_the_refusal_headline_counts_additions_and_removals_separately(repo, capsys):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    git(repo, "add", "f.txt")
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "f.txt: 1 added and 1 removed line(s) staged here are not yours" in err, err


def test_the_commit_command_still_commits_a_line_both_sessions_wrote_with_a_check(repo):
    from masons_mark import install as I
    git(repo, "config", "--unset", "core.hooksPath")
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) == 0
    edit(repo, A, "line 3\n", "line 3\n\nA's line\n")
    edit(repo, B, "line 17\n", "line 17\n\nB's line\n")
    L.touch_live(repo, A)
    L.touch_live(repo, B)
    out = mm(repo, "commit", "-m", "x", "--", "f.txt", env=as_session(A))
    assert out.returncode == 0 and "CHECK f.txt" in out.stderr, out.stderr
    head = git(repo, "show", "HEAD:f.txt").stdout
    assert "line 3\n\nA's line\n" in head and "B's line" not in head
