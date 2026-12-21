"""Regression tests for the final independent review before 0.1.1 (21 December 2026).

Each section names the finding it pins. Every test was written red against 0.1.0 first.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from masons_mark import ledger as L

from conftest import A, B, as_session, edit, git, mm

SUBCOMMANDS = ("commit", "status", "claim", "repair", "install", "uninstall", "hook",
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
