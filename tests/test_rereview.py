"""Regression tests for the second independent review of 0.1.1 (21 Dec 2026).

Each test names the re-review finding it pins. Every one was red on the first 0.1.1
candidate (2338a51) before its fix.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from masons_mark import ledger as L

from conftest import BASE, A, B, as_session, edit, git, mm, shell_edit

Q = "cccccccc-3333-4333-8333-333333333333"


def _quiet(state: Path, session: str) -> None:
    old = time.time() - L.DEFAULT_LIVE_TTL_SECS - 60
    os.utime(state / "live" / L._digest(session), (old, old))


def _stage(repo: Path, text: str, rel: str = "f.txt") -> None:
    path = repo / "staged.tmp"
    path.write_text(text)
    sha = git(repo, "hash-object", "-w", str(path)).stdout.strip()
    path.unlink()
    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{sha},{rel}")


# ── Re-review 1: duplicate ownership with an unknown or a quiet owner ──────────────────────

def test_a_shell_line_and_a_live_peers_identical_line_shrinking_leaves_the_survivor_contested(repo):
    shell_edit(repo, "line 3\n", "line 3\n}\n")
    L.observe(repo, "f.txt", L.UNKNOWN)
    edit(repo, B, "line 17\n", "line 17\n}\n")
    L.touch_live(repo, B)
    shell_edit(repo, "line 3\n}\n", "line 3\n")           # the shell's own copy goes
    owners = L.observe(repo, "f.txt", L.UNKNOWN)[L.line_key("+", "}")]
    assert owners and all(o.startswith(L.CONTESTED) for o in owners), owners
    _stage(repo, BASE.replace("line 17\n", "line 17\n}\n"))
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED


def test_a_quiet_owners_copy_does_not_license_staging_a_live_peers_identical_line(repo, state):
    edit(repo, Q, "line 3\n", "line 3\n}\n")
    edit(repo, B, "line 17\n", "line 17\n}\n")
    L.touch_live(repo, B)
    _quiet(state, Q)
    _stage(repo, BASE.replace("line 17\n", "line 17\n}\n"))   # one copy: which one cannot be told
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED
    v = L.evaluate(repo, "f.txt", A)
    assert v.ambiguous >= 1 and L.line_key("+", "}") in v.ambiguous_keys


# ── Re-review 2: repair touches only the interrupted commit's own paths ────────────────────

def _private_commit(repo: Path, old: str, rel: str = "f.txt") -> str:
    blob = git(repo, "hash-object", "-w", rel).stdout.strip()
    env = {**os.environ, "GIT_INDEX_FILE": str(repo / ".git" / "private-index")}
    git(repo, "read-tree", old, env=env)
    git(repo, "update-index", "--cacheinfo", f"100644,{blob},{rel}", env=env)
    tree = git(repo, "write-tree", env=env).stdout.strip()
    git(repo, "update-ref", "HEAD", git(repo, "commit-tree", tree, "-p", old, "-m", "X").stdout.strip())
    return tree


def test_repair_leaves_a_deliberately_staged_older_version_of_an_unrelated_file(repo):
    (repo / "g.txt").write_text("g original\n")
    git(repo, "add", "g.txt")
    git(repo, "commit", "-qm", "g")
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    g_original = git(repo, "rev-parse", "HEAD:g.txt").stdout.strip()
    edit(repo, A, "line 3\n", "line 3 by A\n")
    tree = _private_commit(repo, old)
    L.begin_inflight(repo, old, ["f.txt"], tree=tree)
    (repo / "g.txt").write_text("g changed later\n")
    git(repo, "commit", "-qm", "later g", "--", "g.txt")
    git(repo, "update-index", "--cacheinfo", f"100644,{g_original},g.txt")   # a deliberate revert
    assert mm(repo, "repair", env=as_session(A)).returncode == 0
    assert git(repo, "ls-files", "-s", "g.txt").stdout.split()[1] == g_original
    assert git(repo, "diff", "--cached", "--quiet", "--", "f.txt").returncode == 0


def test_repair_moves_a_path_a_later_commit_also_changed_to_head_not_to_the_interrupted_commit(repo):
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    old_blob = git(repo, "rev-parse", "HEAD:f.txt").stdout.strip()
    edit(repo, A, "line 3\n", "line 3 by A\n")
    tree = _private_commit(repo, old)
    L.begin_inflight(repo, old, ["f.txt"], tree=tree)
    (repo / "f.txt").write_text((repo / "f.txt").read_text().replace("line 9\n", "line 9 later\n"))
    blob = git(repo, "hash-object", "-w", "f.txt").stdout.strip()
    env = {**os.environ, "GIT_INDEX_FILE": str(repo / ".git" / "private-index")}
    git(repo, "read-tree", "HEAD", env=env)
    git(repo, "update-index", "--cacheinfo", f"100644,{blob},f.txt", env=env)
    later = git(repo, "commit-tree", git(repo, "write-tree", env=env).stdout.strip(), "-p", "HEAD",
                "-m", "later").stdout.strip()
    git(repo, "update-ref", "HEAD", later)
    assert git(repo, "ls-files", "-s", "f.txt").stdout.split()[1] == old_blob   # still the old one
    assert mm(repo, "repair", env=as_session(A)).returncode == 0
    assert git(repo, "ls-files", "-s", "f.txt").stdout.split()[1] == blob       # HEAD's, no revert


def test_repair_finds_an_interrupted_root_commit(tmp_path):
    repo = tmp_path / "fresh"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("first\n")
    env = {**os.environ, "GIT_INDEX_FILE": str(repo / ".git" / "private-index")}
    git(repo, "update-index", "--add", "f.txt", env=env)
    tree = git(repo, "write-tree", env=env).stdout.strip()
    L.begin_inflight(repo, "", ["f.txt"], tree=tree)
    git(repo, "update-ref", "HEAD", git(repo, "commit-tree", tree, "-m", "root").stdout.strip())
    (repo / "g.txt").write_text("later\n")
    git(repo, "add", "g.txt")
    git(repo, "commit", "-qm", "later", "--", "g.txt")
    assert git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "2"
    out = mm(repo, "repair", env=as_session(A))
    assert out.returncode == 0, out.stderr
    assert L._read_inflight(repo) is None
    assert git(repo, "diff", "--cached", "--quiet").returncode == 0


# ── Re-review 3: a 0.1.0 marker cannot be placed when linked worktrees exist ───────────────

def test_a_0_1_0_marker_is_kept_and_explained_when_linked_worktrees_exist(repo, state, tmp_path):
    import json
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "worktree", "add", "-q", "-b", "other", str(tmp_path / "other"), old)
    L.state_dir(repo)
    legacy = state / "inflight.json"
    legacy.write_text(json.dumps({"id": "x", "pid": 999999999, "old": old, "paths": ["f.txt"]}))
    for where in (repo, tmp_path / "other"):
        out = mm(where, "repair", env=as_session(A))
        assert out.returncode == 1 and "worktree" in out.stderr, (out.returncode, out.stdout, out.stderr)
        assert legacy.exists()


# ── Re-review 4: an abnormal git exit and a failed tree capture ────────────────────────────

def _run_commit(repo: Path, monkeypatch, fake_run) -> int:
    from masons_mark import commit as C
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    monkeypatch.setattr(C.subprocess, "run", fake_run)
    return C.run(["-m", "x", "--repo", str(repo), "--", "f.txt"])


def test_git_killed_after_its_own_commit_landed_exits_7_keeps_the_marker_and_never_retries(repo, monkeypatch, capsys):
    from masons_mark import commit as C
    real = subprocess.run
    calls = []

    def killed_after_ref_update(args, *a, **k):
        if args[:1] == ["git"] and "commit" in args[3:4]:
            calls.append(args)    # the ref moves, then git dies before its post-commit hook
            real(["git", "-c", "core.hooksPath=/nonexistent", *args[1:]], *a, **k)
            return subprocess.CompletedProcess(args, -9)
        return real(args, *a, **k)

    edit(repo, A, "line 3\n", "line 3 by A\n")
    code = _run_commit(repo, monkeypatch, killed_after_ref_update)
    assert len(calls) == 1, "never a second commit"
    assert code == C.EXIT_INDETERMINATE and "WAS made" in capsys.readouterr().err
    assert "line 3 by A" in git(repo, "show", "HEAD:f.txt").stdout
    assert git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "2"
    assert L._read_inflight(repo) is not None                       # kept for repair
    monkeypatch.setattr(subprocess, "run", real)
    assert mm(repo, "repair", env=as_session(A)).returncode == 0
    assert L._read_inflight(repo) is None
    assert git(repo, "diff", "--cached", "--quiet", "--", "f.txt").returncode == 0


def test_git_failing_while_another_commit_lands_exits_7_and_keeps_the_marker(repo, monkeypatch):
    from masons_mark import commit as C
    real = subprocess.run

    def someone_else_lands(args, *a, **k):
        if args[:1] == ["git"] and "commit" in args[3:4]:
            (repo / "other.txt").write_text("theirs\n")
            real(["git", "-C", str(repo), "add", "other.txt"], capture_output=True)
            real(["git", "-C", str(repo), "commit", "-qm", "B", "--", "other.txt"], capture_output=True)
            return subprocess.CompletedProcess(args, 1)
        return real(args, *a, **k)

    edit(repo, A, "line 3\n", "line 3 by A\n")
    assert _run_commit(repo, monkeypatch, someone_else_lands) == C.EXIT_INDETERMINATE
    assert L._read_inflight(repo) is not None


def test_a_failed_tree_capture_commits_nothing(repo, monkeypatch):
    from masons_mark import commit as C
    real = C._git

    def no_tree(repo_, *args, **k):
        if args[:1] == ("write-tree",):
            return subprocess.CompletedProcess(args, 128, "", "fatal: broken")
        return real(repo_, *args, **k)

    monkeypatch.setattr(C, "_git", no_tree)
    edit(repo, A, "line 3\n", "line 3 by A\n")
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    head = git(repo, "rev-parse", "HEAD").stdout
    assert C.run(["-m", "x", "--repo", str(repo), "--", "f.txt"]) == C.EXIT_LEDGER_ERROR
    assert git(repo, "rev-parse", "HEAD").stdout == head


# ── Re-review 5: damaged markers keep protecting ───────────────────────────────────────────

@pytest.mark.parametrize("content", ["{broken", "{}", '{"old": "zz", "paths": "f.txt"}',
                                     '{"old": "%s", "paths": ["f.txt"]}' % ("a" * 40 + "junk")])
def test_a_damaged_marker_refuses_plain_commits_and_recovery(repo, content, capsys):
    L.begin_inflight(repo, git(repo, "rev-parse", "HEAD").stdout.strip(), ["f.txt"])
    marker = L._inflight_path(repo)
    marker.write_text(content)
    (repo / "g.txt").write_text("x\n")
    git(repo, "add", "g.txt")
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED
    assert L.guard_staged(repo, "") == L.EXIT_REFUSED
    assert f"rm {marker}" in capsys.readouterr().err        # the way out is named
    out = mm(repo, "repair", env=as_session(A))
    assert out.returncode == 1 and f"rm {marker}" in out.stderr
    assert marker.exists()
    marker.unlink()                                          # taking it: commits work again
    assert L.guard_staged(repo, A) == 0


# ── Re-review 6: claims of ignored paths, and nothing to claim ─────────────────────────────

def test_claiming_an_ignored_file_is_refused_and_nothing_is_claimed(repo):
    (repo / ".gitignore").write_text("*.lock\n")
    (repo / "uv.lock").write_text("x\n")
    shell_edit(repo, "line 3\n", "line 3 by shell\n")
    out = mm(repo, "claim", "f.txt", "uv.lock", env=as_session(A))
    assert out.returncode == 2 and "uv.lock is gitignored" in out.stderr, out.stderr
    owners = L.observe(repo, "f.txt", L.UNKNOWN)[L.line_key("+", "line 3 by shell")]
    assert owners == [L.UNKNOWN]


def test_a_claim_with_nothing_to_claim_exits_3(repo):
    assert mm(repo, "claim", "f.txt", env=as_session(A)).returncode == 3


# ── Re-review 7: an edited 0.1.0 runner line is an edit ────────────────────────────────────

def test_a_check_inserted_into_a_0_1_0_runner_line_is_preserved(repo):
    from masons_mark import install as I
    git(repo, "config", "--unset", "core.hooksPath")
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) == 0
    hook = repo / ".git" / "hooks" / "pre-commit"
    legacy = "".join(ln for ln in hook.read_text().splitlines(True) if not ln.startswith(I.DIGEST_PREFIX))
    hook.write_text(legacy)
    assert I._state(hook) == "ours"
    lines = legacy.splitlines(True)
    at = next(i for i, ln in enumerate(lines) if ln.startswith("  if [ -x "))
    original = lines[at]
    for edited in (original.replace("then ", "then ./local-check || exit 1; ", 1),
                   original.replace(' "$@"', ' "$@"; ./local-check', 1),
                   original.replace("then ", "then echo ", 1),
                   original.replace(' "$@"', ' --extra "$@"', 1)):
        lines[at] = edited
        hook.write_text("".join(lines))
        assert I._state(hook) == "modified", edited
    isolated = ("import sys; sys.path.insert(0, '/opt/lib/src'); "
                "from masons_mark.cli import main; sys.exit(main())")
    for cmd in ([sys.executable, "-m", "masons_mark"], ["/opt/bin/masons-mark"],
                [sys.executable, "-I", "-c", isolated], I.default_command()):
        hook.write_text("".join(ln for ln in I.shim_text("pre-commit", cmd).splitlines(True)
                                if not ln.startswith(I.DIGEST_PREFIX)))
        assert I._state(hook) == "ours", cmd


# ── Re-review 8: a file replaced by a directory of the same name ───────────────────────────

def test_a_file_replaced_by_a_directory_is_not_a_conflict(repo):
    git(repo, "rm", "-q", "--cached", "f.txt")
    (repo / "f.txt").unlink()
    (repo / "f.txt").mkdir()
    (repo / "f.txt" / "a").write_text("a\n")
    (repo / "f.txt" / "b").write_text("b\n")
    git(repo, "add", "f.txt/a", "f.txt/b")
    assert L.resolved_entry(repo, "f.txt", dict(os.environ)) == ""
    assert L.resolved_entry(repo, "f.txt/a", dict(os.environ)).endswith("\tf.txt/a")
    assert L.operation_in_progress(repo) in (None, "")


# ── Re-review 9: a deletion's discarded lines are not "added" lines ────────────────────────

def test_the_refusal_names_lines_a_deletion_would_discard_separately(repo, capsys):
    edit(repo, B, "line 15\n", "line 15\nB's line\n")
    L.touch_live(repo, B)
    os.remove(repo / "f.txt")
    L.observe(repo, "f.txt", L.UNKNOWN)
    git(repo, "rm", "-q", "--cached", "f.txt")
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "would discard 1 line(s)" in err and "1 added" not in err, err
