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
    """The other call was refused or failed, so its end never came. Its entry in `pending` is still there."""
    tell(repo, A, "PreToolUse", "refused")
    assert A in L._record(repo, "f.txt")["pending"]
    swap(repo, "line 3", "by nobody known")
    edit(repo, A, "line 20", "by A", call="c2", start=False)
    assert L.evaluate(repo, "f.txt", A).unstarted == 4


def test_nor_when_somebody_looked_in_between(repo):
    """The look finds the lines while A's failed call still counts as open: they are recorded as "possibly A", and become A's at the end."""
    edit(repo, B, "line 10", "by B")
    tell(repo, A, "PreToolUse", "failed")
    swap(repo, "line 3", "by nobody known")
    swap(repo, "line 20", "by A")
    L.observe(repo, "f.txt", L.UNKNOWN)
    assert L._record(repo, "f.txt")["lines"][L.line_key("+", "by A")] == [L._contested(A)]
    tell(repo, A, "PostToolUse", "c2")
    assert L.evaluate(repo, "f.txt", A).unstarted == 4
    assert commit(repo, A).returncode == 5


def test_nor_when_another_edit_was_open_at_the_end(repo):
    """Then the lines stay "possibly A" for good, and those A's commit takes as well."""
    edit(repo, B, "line 10", "by B")
    tell(repo, A, "PreToolUse", "failed")
    swap(repo, "line 3", "by nobody known")
    swap(repo, "line 20", "by A")
    tell(repo, B, "PreToolUse", "b2")
    tell(repo, A, "PostToolUse", "c2")
    swap(repo, "line 12", "by B too")
    tell(repo, B, "PostToolUse", "b2")
    assert L._record(repo, "f.txt")["lines"][L.line_key("+", "by A")] == [L._contested(A)]
    assert L.evaluate(repo, "f.txt", A).unstarted == 4 and L.evaluate(repo, "f.txt", B).unstarted == 0
    assert commit(repo, A).returncode == 5
    assert L.claim(repo, "f.txt", A) == (2, 2)
    assert commit(repo, A).returncode == 0
    assert "by B" not in git(repo, "show", "HEAD:f.txt")


def test_an_equal_line_that_goes_does_not_settle_it(repo):
    """One copy A's with a doubt, one unknown: when one goes, the other is recorded as possibly A's, as ever."""
    (repo / "f.txt").write_text(BASE + "same\n")
    tell(repo, A, "PostToolUse")
    (repo / "f.txt").write_text(BASE + "same\nsame\n")
    L.observe(repo, "f.txt", L.UNKNOWN)
    (repo / "f.txt").write_text(BASE + "same\n")
    L.observe(repo, "f.txt", L.UNKNOWN)
    assert L._record(repo, "f.txt")["lines"] == {L.line_key("+", "same"): [L._contested(A)]}
    assert L.evaluate(repo, "f.txt", A).unstarted == 1


def test_a_look_during_an_ordinary_edit_raises_no_doubt(repo):
    tell(repo, A, "PreToolUse")
    swap(repo, "line 20", "by A")
    L.observe(repo, "f.txt", L.UNKNOWN)
    tell(repo, A, "PostToolUse")
    v = L.evaluate(repo, "f.txt", A)
    assert not v.unstarted and sum(v.allowed.values()) == 2


@pytest.mark.parametrize("call", ["\ud800", "\udcff", "\x00", "é", " ", "c" * 100_000])
def test_any_id_of_a_call_will_do(repo, call):
    """An error in the hook would leave B's line without an owner, and A's plain commit would take it."""
    edit(repo, A, "line 10", "by A")
    edit(repo, B, "line 20", "by B", call=call)
    assert not L.evaluate(repo, "f.txt", B).unstarted
    git(repo, "add", "f.txt")
    assert L.guard_staged(repo, A, {}) == L.EXIT_REFUSED


def test_two_odd_ids_are_two(repo):
    assert L._call_key("\ud800") != L._call_key("\\ud800") and L._call_key("") == ""


def test_many_doubtful_lines_take_no_longer(repo):
    (repo / "f.txt").write_text(BASE + "same\n" * 60_000)
    tell(repo, A, "PostToolUse")
    start = L.time.monotonic()
    assert L.evaluate(repo, "f.txt", A).unstarted == 60_000
    assert L.claim(repo, "f.txt", A) == (60_000, 0)
    assert L.time.monotonic() - start < 5          # one search per line took 24 s


def test_a_claim_leaves_the_doubt_about_a_file_that_is_away(repo):
    edit(repo, A, "line 20", "by A", start=False)
    text = (repo / "f.txt").read_text()
    (repo / "f.txt").unlink()
    L.claim(repo, "f.txt", B)
    (repo / "f.txt").write_text(text)
    assert L.evaluate(repo, "f.txt", A).unstarted == 2


@pytest.mark.parametrize("slow", [False, True])
def test_an_edit_that_an_older_release_saw_start(repo, monkeypatch, slow):
    """The upgrade happens between the two hooks, also when the approval then takes long and somebody looks in between."""
    tell(repo, A, "PreToolUse")
    with L._FileState(repo, "f.txt") as state:
        del state.data["starts"], state.data["doubts"]
        state.save()
    if slow:
        L.observe(repo, "f.txt", L.UNKNOWN)
        real = L.time.time
        monkeypatch.setattr(L.time, "time", lambda: real() + 600)
        L.observe(repo, "f.txt", L.UNKNOWN)
    swap(repo, "line 20", "by A")
    tell(repo, A, "PostToolUse")
    assert not L.evaluate(repo, "f.txt", A).unstarted
    swap(repo, "line 25", "by A, or not")
    tell(repo, A, "PostToolUse", "c2")          # that start counts once
    assert L.evaluate(repo, "f.txt", A).unstarted == 2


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


def test_equal_lines_are_counted_one_by_one(repo):
    for n in (1, 2):
        (repo / "f.txt").write_text(BASE + "same\n" * n)
        tell(repo, A, "PostToolUse", f"c{n}")
        assert L.evaluate(repo, "f.txt", A).unstarted == n


def test_a_second_end_without_a_start_counts_a_line_once(repo):
    """One copy is A's for certain, one is possibly A's. Two such ends make one doubt, so the certain copy can be committed."""
    edit(repo, B, "line 10", "by B")
    edit(repo, A, "line 3", "line 3\nsame")
    git(repo, "add", "f.txt")
    tell(repo, A, "PreToolUse", "failed")
    swap(repo, "line 20", "line 20\nsame")
    tell(repo, B, "PreToolUse", "b2")
    tell(repo, A, "PostToolUse", "c2")
    assert L.evaluate(repo, "f.txt", A).unstarted == 1
    tell(repo, A, "PostToolUse", "c3")
    v = L.evaluate(repo, "f.txt", A)
    assert (v.unstarted, v.allowed[L.line_key("+", "same")]) == (1, 1)
    tell(repo, B, "PostToolUse", "b2")
    swap(repo, "line 25", "by A")
    tell(repo, A, "PostToolUse", "c4")
    v = L.evaluate(repo, "f.txt", A)
    assert (v.unstarted, v.allowed[L.line_key("+", "same")]) == (3, 1)


def test_a_new_line_of_two_possible_writers_casts_no_doubt_on_another(repo):
    edit(repo, B, "line 10", "by B")
    edit(repo, A, "line 3", "line 3\nsame")
    tell(repo, B, "PreToolUse", "b2")
    swap(repo, "line 20", "line 20\nsame")
    tell(repo, A, "PostToolUse", "c2")
    v = L.evaluate(repo, "f.txt", A)
    assert (v.unstarted, v.contested, v.allowed[L.line_key("+", "same")]) == (0, 1, 1)


def test_of_two_equal_lines_one_can_be_certain(repo):
    edit(repo, B, "line 10", "by B")
    text = (repo / "f.txt").read_text()
    edit(repo, A, "line 30", "line 30\nsame")
    (repo / "f.txt").write_text(text + "same\nsame\n")
    tell(repo, A, "PostToolUse", "c2")
    v = L.evaluate(repo, "f.txt", A)
    assert (v.unknown, v.unstarted, v.allowed[L.line_key("+", "same")]) == (1, 1, 1)


def test_a_file_that_comes_back_brings_its_doubt(repo):
    edit(repo, A, "line 20", "by A", start=False)
    text = (repo / "f.txt").read_text()
    (repo / "f.txt").unlink()
    L.observe(repo, "f.txt", L.UNKNOWN)
    (repo / "f.txt").write_text(text)
    assert L.evaluate(repo, "f.txt", A).unstarted == 2      # the new line and the one it replaced


def test_a_doubt_ends_with_its_line(repo):
    edit(repo, A, "line 20", "by A", start=False)
    swap(repo, "by A", "line 20")
    L.observe(repo, "f.txt", L.UNKNOWN)
    assert L._record(repo, "f.txt")["doubts"] == {}


def test_a_line_of_two_possible_writers_stays_contested(repo):
    """B's edit is open: that already says more than a doubt."""
    tell(repo, B, "PreToolUse", "b1")
    edit(repo, A, "line 20", "by A", start=False)
    v = L.evaluate(repo, "f.txt", A)
    assert v.contested == 2 and not v.unstarted
    assert not {A, L._contested(A)} & set(L._record(repo, "f.txt")["doubts"])


def test_a_commit_ends_the_doubt(repo):
    edit(repo, A, "line 20", "by A", start=False)
    assert commit(repo, A).returncode == 0
    L.settle_commit(repo, A)
    swap(repo, "by A", "line 20")
    git(repo, "commit", "-qam", "back")
    edit(repo, A, "line 20", "by A", call="c2")      # the very same change, now with its start
    v = L.evaluate(repo, "f.txt", A)
    assert not v.unstarted and sum(v.allowed.values()) == 2


def test_a_claim_ends_the_doubt_of_the_claimer_only(repo):
    edit(repo, A, "line 20", "by A", start=False)
    edit(repo, B, "line 10", "by B", start=False)
    assert L.claim(repo, "f.txt", A) == (1, 1)
    assert not L.evaluate(repo, "f.txt", A).unstarted
    assert L.evaluate(repo, "f.txt", B).unstarted == 2
    assert L._record(repo, "f.txt")["lines"] == {k: [s] for s, ks in {
        A: ("-" + "line 20", "+by A"), B: ("-line 10", "+by B")}.items() for k in (L.line_key(x[0], x[1:]) for x in ks)}


def test_the_record_of_who_owns_what_is_the_same_as_with_a_start(repo):
    """Another release, or another session, reads the same owners: going back to 0.5.0 changes nothing for anybody."""
    edit(repo, A, "line 20", "by A", start=False)
    without = L._record(repo, "f.txt")
    assert without["lines"] == {L.line_key("-", "line 20"): [A], L.line_key("+", "by A"): [A]}
    assert without["doubts"] == {A: dict.fromkeys(without["lines"], 1)}


def test_a_doubt_never_outgrows_what_the_session_owns(repo):
    """Another release changed the owners in between and left the doubts as they were."""
    edit(repo, A, "line 20", "by A", start=False)
    with L._FileState(repo, "f.txt") as state:
        state.data["lines"] = {k: [B] for k in state.data["lines"]}
        state.save()
    assert not L.evaluate(repo, "f.txt", A).unstarted
    assert L._record(repo, "f.txt")["doubts"] == {}


@pytest.mark.parametrize(("name", "value"), [(n, v) for n in ("starts", "doubts") for v in (
    1, "x", None, True, [1], [[1, 2]], [["a"]], [[A, None]], {}, {A: 1}, {A: {"+x": "1"}}, {A: {"+x": -5}}, {A: {"+x": 1e400}}, {A: [1]}, {"": {"": 0}})])
def test_damage_beside_the_record_changes_no_decision(repo, name, value):
    """These lists are extra. A damaged one may cost the doubt, never the guard against another session's lines."""
    edit(repo, B, "line 10", "by B")
    git(repo, "add", "f.txt")
    with L._FileState(repo, "f.txt") as state:
        state.data[name] = value
        state.save()
    assert L.guard_staged(repo, A, {}) == L.EXIT_REFUSED
    edit(repo, A, "line 20", "by A", call="c2")
    v = L.evaluate(repo, "f.txt", A)
    assert v.foreign == {B: 2} and sum(v.allowed.values()) == 2 and not v.unstarted


def test_the_note_about_a_shared_file_says_to_claim_first(repo):
    edit(repo, B, "line 10", "by B")
    swap(repo, "line 20", "by A")
    said = tell(repo, A, "PostToolUse")
    assert "Shared file" in said and "claim f.txt" in said
    edit(repo, B, "line 12", "by B too", call="c2")
    assert "claim f.txt" not in tell(repo, B, "PostToolUse", "c2")


def test_the_starts_are_bounded(repo):
    for i in range(L.STARTS_KEPT + 5):
        L.observe(repo, "f.txt", L.UNKNOWN, phase="pre", session=A, call=f"c{i}" * 5000)
    assert len(L._record(repo, "f.txt")["starts"]) == L.STARTS_KEPT
    assert L._record_path(repo, "f.txt").stat().st_size < 20_000


def test_status_names_the_session_only(repo):
    edit(repo, A, "line 20", "by A", start=False)
    assert L.open_files(repo, ["f.txt"]) == {A: ["f.txt"]}
