"""An edit whose start was never reported: its lines may be somebody else's (0.5.1)."""

import os
import subprocess
from pathlib import Path

import pytest

from masons_mark import ledger as L

A, B = "aaaaaaaa-1111", "bbbbbbbb-2222"
BASE = "".join(f"line {i}\n" for i in range(1, 31))


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    for name in L.IDENTITY_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MASONS_MARK_TURNS", "0")
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "T")
    (root / "f.txt").write_text(BASE)
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    return root


def tell(repo: Path, sid: str, event: str, call: str = "c1", name: str = "f.txt") -> str:
    return L.hook({"hook_event_name": event, "tool_name": "Edit", "session_id": sid, "cwd": str(repo),
                   "tool_use_id": call, "tool_input": {"file_path": str(repo / name)}}, {}) or ""


def swap(repo: Path, old: str, new: str) -> None:
    text = (repo / "f.txt").read_text()
    assert old + "\n" in text
    (repo / "f.txt").write_text(text.replace(old + "\n", new + "\n"))


def edit(repo: Path, sid: str, old: str, new: str, call: str = "c1", start: bool = True) -> None:
    if start:
        tell(repo, sid, "PreToolUse", call)
    swap(repo, old, new)
    tell(repo, sid, "PostToolUse", call)


def commit(repo: Path, sid: str, *flags: str) -> subprocess.CompletedProcess:
    env = {**{k: v for k, v in os.environ.items() if k not in L.IDENTITY_VARS}, "MASONS_MARK_SESSION": sid}
    import sys
    return subprocess.run([sys.executable, "-m", "masons_mark", "commit", "-m", "x", *flags, "--", "f.txt"], cwd=repo, env=env,
                          capture_output=True, text=True)


def test_the_session_commits_alone_and_is_told(repo):
    swap(repo, "line 3", "by nobody known")
    edit(repo, A, "line 20", "by A", start=False)
    v = L.evaluate(repo, "f.txt", A)
    assert not v.shared and v.unstarted == 4 and sum(v.allowed.values()) == 4
    done = commit(repo, A)
    assert done.returncode == 0 and "the start of an edit was not reported" in done.stderr and "4 line(s)" in done.stderr
    assert "by nobody known" in git(repo, "show", "HEAD:f.txt")


def test_a_plain_commit_is_told_too(repo, capsys):
    edit(repo, A, "line 20", "by A", start=False)
    git(repo, "add", "f.txt")
    assert L.guard_staged(repo, A, {}) == 0
    assert "the start of an edit was not reported" in capsys.readouterr().err


def test_in_a_shared_file_the_session_has_to_claim(repo):
    edit(repo, B, "line 10", "by B")
    swap(repo, "line 3", "by nobody known")
    edit(repo, A, "line 20", "by A", start=False)
    done = commit(repo, A)
    assert done.returncode == 5 and "whose start was not reported" in done.stderr
    assert L.claim(repo, "f.txt", A) == (2, 2)
    assert commit(repo, A).returncode == 0
    assert "by B" not in git(repo, "show", "HEAD:f.txt") and "by A" in git(repo, "show", "HEAD:f.txt")


@pytest.mark.parametrize("start", [True, False])
def test_for_everyone_else_nothing_changes(repo, start):
    """Marked "unknown", these lines would be free for anyone to commit. They stay A's, start or no start."""
    edit(repo, A, "line 20", "by A", start=start)
    edit(repo, B, "line 10", "by B")
    v = L.evaluate(repo, "f.txt", B)
    assert v.foreign == {A: 2} and not v.unknown and not v.contested and not v.unstarted
    assert L.claim(repo, "f.txt", B) == (0, 0)
    assert commit(repo, B).returncode == 0
    assert "by A" not in git(repo, "show", "HEAD:f.txt") and "by A" in (repo / "f.txt").read_text()


def test_the_file_going_away_still_needs_the_other_session(repo):
    edit(repo, A, "line 20", "by A", start=False)
    (repo / "f.txt").unlink()
    v = L.evaluate(repo, "f.txt", B, claims=["f.txt"])
    assert v.vanished == {A: 1}


def test_a_later_normal_edit_does_not_make_it_certain(repo):
    edit(repo, A, "line 20", "by A", start=False)
    edit(repo, A, "line 25", "by A again", call="c2")
    assert L.evaluate(repo, "f.txt", A).unstarted == 2


def test_a_slow_approval_is_no_lost_start(repo, monkeypatch):
    tell(repo, A, "PreToolUse")
    real = L.time.time
    monkeypatch.setattr(L.time, "time", lambda: real() + 4 * 3600)
    L.observe(repo, "f.txt", L.UNKNOWN)      # any look in between forgets the open edit
    swap(repo, "line 20", "by A")
    tell(repo, A, "PostToolUse")
    assert not L.evaluate(repo, "f.txt", A).unstarted


@pytest.mark.parametrize("ids", [("c1", "c2"), ("", "")])
def test_two_edits_of_one_session_at_once(repo, ids):
    for call in ids:
        tell(repo, A, "PreToolUse", call)
    for call, n in zip(ids, (20, 25), strict=True):
        swap(repo, f"line {n}", f"by A, {n}")
        tell(repo, A, "PostToolUse", call)
    assert not L.evaluate(repo, "f.txt", A).unstarted


def test_a_commit_between_start_and_end(repo):
    edit(repo, A, "line 5", "by A", call="c1")
    tell(repo, A, "PreToolUse", "c2")
    assert commit(repo, A).returncode == 0
    L.settle_commit(repo, A)
    swap(repo, "line 20", "by A, later")
    tell(repo, A, "PostToolUse", "c2")
    assert not L.evaluate(repo, "f.txt", A).unstarted


def test_an_end_reported_twice(repo):
    edit(repo, A, "line 20", "by A")
    tell(repo, A, "PostToolUse")
    assert not L.evaluate(repo, "f.txt", A).unstarted
    swap(repo, "line 3", "by nobody known")
    tell(repo, A, "PostToolUse")
    assert L.evaluate(repo, "f.txt", A).unstarted == 2


def test_the_start_of_another_call_is_not_this_ones(repo):
    tell(repo, A, "PreToolUse", "refused")
    L.observe(repo, "f.txt", L.UNKNOWN)
    with L._FileState(repo, "f.txt") as state:
        state.data["pending"] = {}
        state.save()
    edit(repo, A, "line 20", "by A", call="c2", start=False)
    assert L.evaluate(repo, "f.txt", A).unstarted == 2


def test_an_edit_that_an_older_release_saw_start(repo):
    """The upgrade happens between the two hooks."""
    tell(repo, A, "PreToolUse")
    with L._FileState(repo, "f.txt") as state:
        del state.data["starts"]
        state.save()
    swap(repo, "line 20", "by A")
    tell(repo, A, "PostToolUse")
    assert not L.evaluate(repo, "f.txt", A).unstarted


def test_a_new_file_in_a_new_folder(repo):
    tell(repo, A, "PreToolUse", name="new/deep/g.txt")
    (repo / "new/deep").mkdir(parents=True)
    (repo / "new/deep/g.txt").write_text("x\n")
    tell(repo, A, "PostToolUse", name="new/deep/g.txt")
    assert L.evaluate(repo, "new/deep/g.txt", A).unstarted == 0


def test_identical_lines_keep_the_doubt(repo):
    (repo / "f.txt").write_text(BASE + "same\n")
    tell(repo, A, "PostToolUse")
    edit(repo, A, "line 30", "line 30\nsame", call="c2")
    (repo / "f.txt").write_text(BASE + "same\n")     # one of the two copies goes: which one is not known
    L.observe(repo, "f.txt", L.UNKNOWN)
    assert L.evaluate(repo, "f.txt", A).unstarted == 1


def test_a_commit_takes_the_sessions_own_credit_first(repo):
    doubtful = L._unstarted(A)
    L.touch_live(repo, A)
    assert L._debit(repo, [L.UNKNOWN, doubtful], 1, A) == [L.UNKNOWN]
    assert L._debit(repo, [doubtful, L.UNKNOWN], 1, B) == [doubtful]


def test_the_starts_are_bounded(repo):
    for i in range(L.STARTS_KEPT + 5):
        L.observe(repo, "f.txt", L.UNKNOWN, phase="pre", session=A, call=f"c{i}")
    assert len(L._record(repo, "f.txt")["starts"]) == L.STARTS_KEPT


def test_status_names_the_session_only(repo):
    edit(repo, A, "line 20", "by A", start=False)
    assert L.open_files(repo, ["f.txt"]) == {A: ["f.txt"]}
