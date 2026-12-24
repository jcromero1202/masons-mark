"""Shared fixtures. Every test runs in a throwaway git repo with private state. No network."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from masons_mark import ledger as L
from masons_mark import words

A = "aaaaaaaa-1111-4111-8111-111111111111"
B = "bbbbbbbb-2222-4222-8222-222222222222"
BASE = "".join(f"line {i}\n" for i in range(1, 21))
MM = [sys.executable, "-m", "masons_mark"]
IDENTITY_VARS = ("MASONS_MARK_SESSION", "CODEX_SESSION_ID", "CLAUDE_CODE_SESSION_ID")


def git(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          timeout=30, env=env)


def as_session(session: str) -> dict:
    """Environment overrides that make a child process run as `session` (or nobody)."""
    env = {name: "" for name in IDENTITY_VARS}
    env["MASONS_MARK_SESSION"] = session
    return env


def mm(repo: Path, *args: str, env: dict | None = None, stdin: str | None = None
       ) -> subprocess.CompletedProcess:
    return subprocess.run([*MM, *args], cwd=repo, capture_output=True, text=True, timeout=120,
                          input=stdin, env={**os.environ, **(env or {})})


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """No user or system git config, no inherited identity, private state, no labels."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("MASONS_MARK_LABELS", "0")
    monkeypatch.setenv("MASONS_MARK_NOTES", "0")
    state = tmp_path / "state"
    monkeypatch.setenv("MASONS_MARK_STATE_DIR", str(state))
    for name in (*IDENTITY_VARS, "MASONS_MARK_ADOPT", "MASONS_MARK_CLAIM", "MASONS_MARK_ENFORCE",
                 "MASONS_MARK_OFF", "MASONS_MARK_ALLOW_AMEND", "MASONS_MARK_LIVE_TTL",
                 "MASONS_MARK_LOCK_WAIT", "MASONS_MARK_TURNS", "MASONS_MARK_COMMAND",
                 "GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    for remembered in (L.NAMED, L.WROTE, words._agents):
        remembered.clear()
    monkeypatch.setattr(words, "_spent", 0.0)
    L._ensure_root.cache_clear()
    return state


@pytest.fixture()
def state(isolated):
    """The state directory itself: `masons-mark/` inside MASONS_MARK_STATE_DIR."""
    return isolated / "masons-mark"


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "test@example.com")
    git(r, "config", "user.name", "Test")
    git(r, "config", "core.hooksPath", str(tmp_path / "no-such-hooks"))
    (r / "f.txt").write_text(BASE)
    git(r, "add", "f.txt")
    git(r, "commit", "-q", "-m", "base")
    return r


def edit(repo: Path, session: str, old: str, new: str, rel: str = "f.txt") -> None:
    """One edit-tool call: observe before (unknown) and after (this session)."""
    L.observe(repo, rel, L.UNKNOWN)
    path = repo / rel
    text = path.read_text()
    assert text.count(old) == 1
    path.write_text(text.replace(old, new))
    L.observe(repo, rel, session)


def shell_edit(repo: Path, old: str, new: str, rel: str = "f.txt") -> None:
    """A change no edit hook saw (sed, a script, a formatter)."""
    path = repo / rel
    text = path.read_text()
    assert text.count(old) == 1
    path.write_text(text.replace(old, new))
