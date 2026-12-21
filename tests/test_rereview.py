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
    L.begin_inflight(repo, git(repo, "rev-parse", "HEAD").stdout.strip(), ["f.txt"],
                     tree=git(repo, "rev-parse", "HEAD^{tree}").stdout.strip())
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


# ── Re-review 7 (second re-review 5): a 0.1.0 shim is kept, never judged ───────────────────

def test_install_keeps_every_0_1_0_shim_and_the_users_own_earlier_hook(repo):
    from masons_mark import install as I
    git(repo, "config", "--unset", "core.hooksPath")
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-commit.masons-mark-backup").write_text("#!/bin/sh\necho users-own\n")
    wrapper = I.shim_text("pre-commit", ["/opt/team/check-and-run"])
    old = "".join(ln for ln in wrapper.splitlines(True) if not ln.startswith(I.DIGEST_PREFIX))
    (hooks / "pre-commit").write_text(old)
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) == 0
    assert (hooks / ("pre-commit" + I.LEGACY_SUFFIX)).read_text() == old        # byte for byte
    assert (hooks / "pre-commit.masons-mark-backup").read_text().endswith("users-own\n")
    assert I._state(hooks / "pre-commit") == "ours"
    assert I.uninstall(repo) == 0
    assert (hooks / "pre-commit").read_text().endswith("users-own\n")       # restored
    assert (hooks / ("pre-commit" + I.LEGACY_SUFFIX)).read_text() == old


def test_a_taken_0_1_0_backup_name_refuses_and_leaves_the_shim(repo, capsys):
    from masons_mark import install as I
    git(repo, "config", "--unset", "core.hooksPath")
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    old = "".join(ln for ln in I.shim_text("pre-commit", ["/opt/bin/masons-mark"]).splitlines(True)
                  if not ln.startswith(I.DIGEST_PREFIX))
    (hooks / "pre-commit").write_text(old)
    (hooks / ("pre-commit" + I.LEGACY_SUFFIX)).write_text("taken\n")
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) == 1
    assert (hooks / "pre-commit").read_text() == old
    assert (hooks / ("pre-commit" + I.LEGACY_SUFFIX)).read_text() == "taken\n"
    assert I.uninstall(repo) == 1 and (hooks / "pre-commit").read_text() == old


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


# ── Second re-review ──────────────────────────────────────────────────────────────────────
# Each test below was red against be55bda.

def _marker_with(repo: Path, **fields) -> Path:
    import json
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    L.begin_inflight(repo, old, ["f.txt"], tree=git(repo, "rev-parse", "HEAD^{tree}").stdout.strip())
    path = L._inflight_path(repo)
    data = json.loads(path.read_text())
    data.update(fields)
    for k in [k for k, v in fields.items() if v is None]:
        data.pop(k)
    path.write_text(json.dumps(data))
    return path


@pytest.mark.parametrize("fields", [{"paths": []}, {"tree": None}, {"tree": ""},
                                    {"git_dir": "/elsewhere/.git"}, {"git_dir": None}])
def test_an_incomplete_current_marker_refuses_and_names_the_file(repo, fields, capsys):
    marker = _marker_with(repo, **fields)
    (repo / "g.txt").write_text("x\n")
    git(repo, "add", "g.txt")
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED
    assert f"rm {marker}" in capsys.readouterr().err
    out = mm(repo, "repair", env=as_session(A))
    assert out.returncode == 1 and f"rm {marker}" in out.stderr and marker.exists()


def test_repair_refuses_while_an_affected_path_is_in_conflict(repo):
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    old_blob = git(repo, "rev-parse", "HEAD:f.txt").stdout.strip()
    edit(repo, A, "line 3\n", "line 3 by A\n")
    tree = _private_commit(repo, old)
    L.begin_inflight(repo, old, ["f.txt"], tree=tree)
    zero = "0" * 40
    records = f"0 {zero}\tf.txt\0" + "".join(f"100644 {old_blob} {n}\tf.txt\0" for n in (1, 2, 3))
    subprocess.run(["git", "-C", str(repo), "update-index", "-z", "--index-info"],
                   input=records.encode(), check=True)
    stages = git(repo, "ls-files", "-s", "f.txt").stdout
    out = mm(repo, "repair", env=as_session(A))
    assert out.returncode == 1 and "conflict" in out.stderr, out.stderr
    assert git(repo, "ls-files", "-s", "f.txt").stdout == stages      # untouched
    assert L._read_inflight(repo) is not None


def test_an_unreadable_head_after_git_ran_exits_7_and_keeps_the_marker(repo, monkeypatch):
    from masons_mark import commit as C
    real_run, real_head = subprocess.run, L.head_sha
    state = {"ran": False}

    def killed(args, *a, **k):
        if args[:1] == ["git"] and "commit" in args[3:4]:
            state["ran"] = True
            real_run(["git", "-c", "core.hooksPath=/nonexistent", *args[1:]], *a, **k)
            return subprocess.CompletedProcess(args, -9)
        return real_run(args, *a, **k)

    def head(*a, **k):
        if state["ran"]:
            raise L.GitError("cannot read HEAD")
        return real_head(*a, **k)

    edit(repo, A, "line 3\n", "line 3 by A\n")
    monkeypatch.setattr(L, "head_sha", head)
    assert _run_commit(repo, monkeypatch, killed) == C.EXIT_INDETERMINATE
    monkeypatch.setattr(L, "head_sha", real_head)
    monkeypatch.setattr(subprocess, "run", real_run)
    assert L._read_inflight(repo) is not None


def test_a_hook_that_rewrites_staged_files_still_commits_and_resyncs(repo, tmp_path):
    hooks = tmp_path / "fmt-hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nprintf 'formatted\\n' >> f.txt && git add f.txt\n")
    (hooks / "pre-commit").chmod(0o755)
    git(repo, "config", "core.hooksPath", str(hooks))
    edit(repo, A, "line 3\n", "line 3 by A\n")
    out = mm(repo, "commit", "-m", "x", "--", "f.txt", env=as_session(A))
    assert out.returncode == 0, out.stderr
    head = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    assert f"committed {head}" in out.stderr
    assert "formatted" in git(repo, "show", "HEAD:f.txt").stdout
    assert L._read_inflight(repo) is None
    assert git(repo, "ls-files", "-s", "f.txt").stdout.split()[1] == \
        git(repo, "rev-parse", "HEAD:f.txt").stdout.strip()


@pytest.mark.parametrize("children", [["a"], ["a", "b"]])
def test_the_commit_command_commits_a_file_replaced_by_a_directory(repo, children):
    git(repo, "rm", "-q", "--cached", "f.txt")
    (repo / "f.txt").unlink()
    (repo / "f.txt").mkdir()
    for c in children:
        (repo / "f.txt" / c).write_text(c + "\n")
        git(repo, "add", f"f.txt/{c}")
    out = mm(repo, "commit", "-m", "dir", "--", "f.txt", env=as_session(A))
    assert out.returncode == 0, out.stderr
    listed = git(repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.split()
    assert sorted(listed) == sorted(f"f.txt/{c}" for c in children)


def test_one_discarded_contested_line_is_counted_once(repo, state, capsys):
    edit(repo, B, "line 15\n", "line 15\nshared\n")
    edit(repo, Q, "line 16\n", "line 16\nshared\n")
    L.touch_live(repo, B)
    L.touch_live(repo, Q)
    shell_edit(repo, "line 16\nshared\n", "line 16\n")   # one copy goes: the survivor is !B,Q
    L.observe(repo, "f.txt", L.UNKNOWN)
    os.remove(repo / "f.txt")
    L.observe(repo, "f.txt", L.UNKNOWN)
    git(repo, "rm", "-q", "--cached", "f.txt")
    assert L.guard_staged(repo, A) == L.EXIT_REFUSED
    assert "would discard 1 line(s)" in capsys.readouterr().err


# ── Third re-review (December 2026): regressions in the round-three delta ─────


def test_files_a_hook_adds_to_the_commit_are_moved_in_the_shared_index_too(repo, tmp_path):
    (repo / "g.txt").write_text("g\n")
    git(repo, "add", "g.txt")
    git(repo, "commit", "-q", "-m", "g")
    hooks = tmp_path / "gen-hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nprintf 'generated\\n' >> g.txt && git add g.txt\n")
    (hooks / "pre-commit").chmod(0o755)
    git(repo, "config", "core.hooksPath", str(hooks))
    edit(repo, A, "line 3\n", "line 3 by A\n")
    out = mm(repo, "commit", "-m", "x", "--", "f.txt", env=as_session(A))
    assert out.returncode == 0, out.stderr
    assert "generated" in git(repo, "show", "HEAD:g.txt").stdout
    for rel in ("f.txt", "g.txt"):  # no staged reversal of either committed file
        assert git(repo, "diff", "--cached", "--quiet", "--", rel).returncode == 0, rel


def test_a_failure_while_removing_the_marker_does_not_undo_a_successful_commit(repo, monkeypatch, capsys):
    from masons_mark import commit as C

    def broken(*a, **k):
        raise subprocess.TimeoutExpired("git", 5)

    edit(repo, A, "line 3\n", "line 3 by A\n")
    monkeypatch.setattr(L, "end_inflight", broken)
    monkeypatch.setenv("MASONS_MARK_SESSION", A)
    assert C.run(["-m", "x", "--repo", str(repo), "--", "f.txt"]) == C.EXIT_OK
    assert "line 3 by A" in git(repo, "show", "HEAD:f.txt").stdout
    assert "repair" in capsys.readouterr().err


def test_a_peer_commit_on_top_of_ours_gets_no_advice_to_restore_from_HEAD_1(repo, monkeypatch, capsys):
    real_run = subprocess.run

    def then_peer(args, *a, **k):
        done = real_run(args, *a, **k)
        if args[:1] == ["git"] and "commit" in args[3:4] and done.returncode == 0:
            env = {**os.environ, "GIT_INDEX_FILE": str(repo / ".git" / "peer-index")}
            git(repo, "read-tree", "HEAD", env=env)
            (repo / ".git" / "peer.blob").write_text("peer\n")
            blob = git(repo, "hash-object", "-w", str(repo / ".git" / "peer.blob")).stdout.strip()
            git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},peer.txt", env=env)
            tree = git(repo, "write-tree", env=env).stdout.strip()
            peer = git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "peer").stdout.strip()
            git(repo, "update-ref", "HEAD", peer)
        return done

    edit(repo, A, "line 3\n", "line 3 by A\n")
    assert _run_commit(repo, monkeypatch, then_peer) == 0
    ours = git(repo, "rev-parse", "--short", "HEAD~1").stdout.strip()
    err = capsys.readouterr().err
    assert f"committed {ours}" in err
    assert "HEAD~1" not in err


def test_a_current_shim_with_a_line_inserted_above_its_digest_counts_as_edited(repo):
    from masons_mark import install as I
    git(repo, "config", "--unset", "core.hooksPath")
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) == 0
    hook = repo / ".git" / "hooks" / "pre-commit"
    lines = hook.read_text().splitlines(True)
    hook.write_text(lines[0] + "check || exit 1\n" + "".join(lines[1:]))
    edited = hook.read_text()
    assert I._state(hook) == "modified"
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) != 0
    assert hook.read_text() == edited


# ── Fourth re-review: a hook rewrite followed at once by a peer commit ────────


def test_an_unidentifiable_commit_refuses_plain_commits_until_checked(repo, tmp_path, monkeypatch, capsys):
    from masons_mark import commit as C
    (repo / "g.txt").write_text("g\n")
    git(repo, "add", "g.txt")
    git(repo, "commit", "-q", "-m", "g")
    hooks = tmp_path / "gen-hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nprintf 'generated\\n' >> g.txt && git add g.txt\n")
    (hooks / "pre-commit").chmod(0o755)
    git(repo, "config", "core.hooksPath", str(hooks))
    edit(repo, A, "line 3\n", "line 3 by A\n")
    git(repo, "add", "f.txt")                       # already staged, as in the review
    real_run = subprocess.run

    def then_peer(args, *a, **k):
        done = real_run(args, *a, **k)
        if args[:1] == ["git"] and "commit" in args[3:4] and done.returncode == 0:
            env = {**os.environ, "GIT_INDEX_FILE": str(repo / ".git" / "peer-index")}
            git(repo, "read-tree", "HEAD", env=env)
            (repo / ".git" / "peer.blob").write_text("peer\n")
            blob = git(repo, "hash-object", "-w", str(repo / ".git" / "peer.blob")).stdout.strip()
            git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},peer.txt", env=env)
            tree = git(repo, "write-tree", env=env).stdout.strip()
            peer = git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "peer").stdout.strip()
            git(repo, "update-ref", "HEAD", peer)
        return done

    assert _run_commit(repo, monkeypatch, then_peer) == C.EXIT_INDETERMINATE
    monkeypatch.setattr(subprocess, "run", real_run)
    marker = L._marker(repo)
    assert marker is not None and marker.exists()
    capsys.readouterr()
    # The index still holds g's pre-hook version; a plain commit now would undo it.
    assert L.guard_reversal(repo, {**os.environ, "MASONS_MARK_SESSION": B}) == L.EXIT_REFUSED
    assert str(marker) in capsys.readouterr().err
