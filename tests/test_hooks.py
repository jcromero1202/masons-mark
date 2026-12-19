"""The installed git hooks and the CLI, end to end through real `git commit` calls."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from masons_mark import install as I
from masons_mark import ledger as L

from conftest import MM, A, B, as_session, edit, git, mm


@pytest.fixture()
def hooked(repo):
    git(repo, "config", "--unset", "core.hooksPath")
    assert I.install(repo, cmd=[sys.executable, "-m", "masons_mark"]) == 0
    return repo


def plain_commit(repo, session, *args):
    return git(repo, "commit", "-q", *args, env={**os.environ, **as_session(session)})


# ── amend guard ──────────────────────────────────────────────────────────────


def test_amend_of_your_own_commit_passes(hooked):
    assert plain_commit(hooked, A, "--allow-empty", "-m", "mine").returncode == 0
    assert plain_commit(hooked, A, "--allow-empty", "--amend", "-m", "reworded").returncode == 0


def test_amend_onto_a_concurrent_sessions_commit_is_refused_even_with_dash_m(hooked):
    assert plain_commit(hooked, A, "--allow-empty", "-m", "mine").returncode == 0
    assert plain_commit(hooked, B, "--allow-empty", "-m", "theirs, seconds later").returncode == 0
    out = plain_commit(hooked, A, "--allow-empty", "--amend", "-m", "fix my typo")
    assert out.returncode != 0
    assert "amend refused" in out.stderr and "follow-up commit" in out.stderr
    assert git(hooked, "log", "-1", "--format=%s").stdout.strip() == "theirs, seconds later"
    abbreviated = plain_commit(hooked, A, "--allow-empty", "--amen", "-m", "sneaky")
    assert abbreviated.returncode != 0 and "amend refused" in abbreviated.stderr


def test_taking_over_may_amend_the_predecessor_on_purpose(hooked):
    assert plain_commit(hooked, B, "--allow-empty", "-m", "predecessor").returncode == 0
    assert plain_commit(hooked, A, "--allow-empty", "--amend", "-m", "x").returncode != 0
    env = {**os.environ, **as_session(A), "MASONS_MARK_ADOPT": B[:8]}
    assert git(hooked, "commit", "-q", "--allow-empty", "--amend", "-m", "taken over",
               env=env).returncode == 0


def test_amend_of_a_pushed_head_is_refused_for_its_own_author(hooked, tmp_path):
    assert plain_commit(hooked, A, "--allow-empty", "-m", "mine").returncode == 0
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(hooked, "remote", "add", "origin", str(remote))
    assert git(hooked, "push", "-q", "origin", "main").returncode == 0
    out = plain_commit(hooked, A, "--allow-empty", "--amend", "-m", "rewrite published")
    assert out.returncode != 0 and "already on origin" in out.stderr


def test_a_plain_commit_is_never_treated_as_an_amend(hooked):
    assert plain_commit(hooked, B, "--allow-empty", "-m", "theirs").returncode == 0
    assert plain_commit(hooked, A, "--allow-empty", "-m", "mine on top").returncode == 0
    assert plain_commit(hooked, A, "--allow-empty", "-C", "HEAD").returncode == 0


def test_the_post_commit_hook_records_the_owner(hooked):
    assert plain_commit(hooked, A, "--allow-empty", "-m", "mine").returncode == 0
    head = git(hooked, "rev-parse", "HEAD").stdout.strip()
    assert L.commit_owner(hooked, head) == A


# ── staged-line guard ────────────────────────────────────────────────────────


def test_the_real_hook_refuses_foreign_lines_for_a_known_session(hooked):
    edit(hooked, B, "line 15\n", "line 15 by B\n")
    edit(hooked, A, "line 3\n", "line 3 by A\n")
    L.touch_live(hooked, B)
    git(hooked, "add", "f.txt")
    out = plain_commit(hooked, A, "-m", "staged commit")
    assert out.returncode != 0 and "not yours" in out.stderr  # enforced by default
    assert git(hooked, "log", "-1", "--format=%s").stdout.strip() == "base"
    taken = git(hooked, "commit", "-q", "-m", "with adoption", env={
        **os.environ, **as_session(A), "MASONS_MARK_ADOPT": "any"})
    assert taken.returncode == 0


def test_the_real_hook_fails_open_for_an_unidentified_committer(hooked):
    edit(hooked, B, "line 15\n", "line 15 by B\n")
    L.touch_live(hooked, B)
    git(hooked, "add", "f.txt")
    out = plain_commit(hooked, "", "-m", "a person at a terminal")
    assert out.returncode == 0, out.stderr


def test_the_hooks_fail_open_when_masons_mark_cannot_run(hooked):
    """A broken or missing install must never block a commit."""
    for name in I.HOOKS:
        p = hooked / ".git" / "hooks" / name
        p.write_text(I.shim_text(name, ["/nonexistent/masons-mark"]))
    edit(hooked, B, "line 15\n", "line 15 by B\n")
    edit(hooked, A, "line 3\n", "line 3 by A\n")
    L.touch_live(hooked, B)
    git(hooked, "add", "f.txt")
    env = {**os.environ, **as_session(A), "PATH": "/usr/bin:/bin"}
    assert git(hooked, "commit", "-q", "-m", "x", env=env).returncode == 0


def test_the_hooks_fail_open_when_the_interpreter_cannot_import_masons_mark(hooked):
    """`python -m missing_module` exits 1 on its own. Exit status alone must not block."""
    for name in I.HOOKS:
        p = hooked / ".git" / "hooks" / name
        p.write_text(I.shim_text(name, [sys.executable, "-I", "-m", "no_such_module_here"]))
    edit(hooked, B, "line 15\n", "line 15 by B\n")
    edit(hooked, A, "line 3\n", "line 3 by A\n")
    L.touch_live(hooked, B)
    git(hooked, "add", "f.txt")
    out = plain_commit(hooked, A, "-m", "x")
    assert out.returncode == 0, out.stderr
    assert "No module named" in out.stderr


def test_the_pre_commit_shim_blocks_only_on_exit_1_with_the_refusal_token():
    text = I.shim_text("pre-commit", ["/x/masons-mark"])
    assert text.count('if [ "$rc" -eq 1 ] && [ "$out" = refuse ]; then exit 1; fi') == 2
    assert text.rstrip().endswith("exit 0")


def test_the_default_command_works_without_pythonpath(repo, monkeypatch):
    monkeypatch.setattr(I.shutil, "which", lambda name: None)
    cmd = I.default_command()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    out = subprocess.run([*cmd, "--version"], capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0 and out.stdout.strip() == __import__("masons_mark").__version__


# ── install ──────────────────────────────────────────────────────────────────


def test_install_refuses_a_foreign_hook_and_keeps_a_backup_with_force(repo, capsys):
    git(repo, "config", "--unset", "core.hooksPath")
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-commit").write_text("#!/bin/sh\necho mine\n")
    assert I.install(repo, cmd=["/x/mm"]) == 1
    err = capsys.readouterr().err
    assert "was not written by masons-mark" in err and "guard-staged" in err
    assert (hooks / "pre-commit").read_text() == "#!/bin/sh\necho mine\n"
    assert I.install(repo, cmd=["/x/mm"], force=True) == 0
    assert (hooks / "pre-commit.masons-mark-backup").read_text() == "#!/bin/sh\necho mine\n"
    assert I.MARKER in (hooks / "pre-commit").read_text()
    assert I.install(repo, cmd=["/x/mm"]) == 0, "re-installing over its own shims is fine"


def test_install_will_not_write_into_a_hooks_dir_outside_the_repository(repo, tmp_path):
    outside = tmp_path / "shared-hooks"
    git(repo, "config", "core.hooksPath", str(outside))
    assert I.install(repo, cmd=["/x/mm"]) == 1
    assert not outside.exists()


def test_install_prints_the_claude_code_settings_and_they_match_the_example(repo, capsys):
    git(repo, "config", "--unset", "core.hooksPath")
    assert I.install(repo, cmd=["/x/mm"]) == 0
    out = capsys.readouterr().out
    printed = json.loads(out[out.index("{"):])
    from pathlib import Path
    example = Path(__file__).resolve().parents[1] / "examples" / "claude-code-settings.json"
    expected = json.loads(example.read_text().replace('"masons-mark hook"', '"/x/mm hook"'))
    assert printed == expected, "the printed settings call the same command the git hooks use"


# ── CLI ──────────────────────────────────────────────────────────────────────


def test_the_cli_hook_is_fail_open_and_prints_valid_json(repo):
    payload = json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Edit",
                          "session_id": A, "tool_input": {"file_path": "/nonexistent/x"}})
    out = mm(repo, "hook", stdin=payload)
    assert out.returncode == 0 and out.stdout == ""
    broken = mm(repo, "hook", stdin="{not json")
    assert broken.returncode == 0 and "skipped after internal error" in broken.stderr


def test_the_cli_hook_returns_additional_context_for_a_shared_file(repo):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    L.touch_live(repo, B)
    pre = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "session_id": A,
           "cwd": str(repo), "tool_input": {"file_path": "f.txt"}}
    assert mm(repo, "hook", stdin=json.dumps(pre)).stdout == ""
    (repo / "f.txt").write_text((repo / "f.txt").read_text().replace("line 3\n", "line 3 A\n"))
    out = mm(repo, "hook", stdin=json.dumps({**pre, "hook_event_name": "PostToolUse"}))
    ctx = json.loads(out.stdout)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "PostToolUse" and "Shared file: f.txt" in ctx["additionalContext"]


def test_hook_commands_fail_open_outside_a_repository(tmp_path):
    outside = tmp_path / "plain-dir"
    outside.mkdir()
    for cmd in ("guard-staged", "guard-amend", "settle"):
        out = subprocess.run([*MM, cmd], cwd=outside, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, (cmd, out.stderr)


def test_status_and_claim_through_the_cli(repo):
    edit(repo, B, "line 15\n", "line 15 by B\n")
    out = mm(repo, "status", env=as_session(A))
    assert out.returncode == 0 and "f.txt" in out.stdout and B[:8] in out.stdout
    no_id = mm(repo, "claim", "f.txt", env=as_session(""))
    assert no_id.returncode == 2 and "MASONS_MARK_SESSION" in no_id.stderr
    assert mm(repo, "-C", str(repo), "status", env=as_session(A)).returncode == 0
