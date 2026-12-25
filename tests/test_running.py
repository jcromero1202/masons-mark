"""What every session is running, for `masons-mark status`. Read from Claude Code's own log, and never a reason to refuse."""

from __future__ import annotations

import io
import json
import os
import time
from pathlib import Path

import pytest

from masons_mark import lookup, others, words
from masons_mark import turns as T
from test_words import CHANGE, Logged, stamp

from conftest import A, B

HEAD = "Commands that have not ended (this does not say whether they get anywhere):"
TASK = "b1cd2ef3g"


class Busy(Logged):
    """Sessions that are open, in this process, since three hours ago."""

    def open(self, sid: str, n: int, name: str = "Fix the login", **more: object) -> None:
        self.name(sid, name, n, **{"pid": os.getpid(), "startedAt": (time.time() - 10800) * 1000, **more})
        self.bash(sid, "ls")
        self.log(sid)

    def add(self, sid: str, *rows: dict, log: Path | None = None) -> None:
        with (log or self.log(sid)).open("a") as file:
            file.write("".join(json.dumps(r) + "\n" for r in rows))

    def begin(self, sid: str, why: object, ago: float, asked: bool = True, task: str = TASK, log: Path | None = None) -> str:
        """A command that Claude Code runs in the background: asked for, or moved there when it had begun."""
        at = time.time() - ago
        self.note(sid, "make all", why, at, None, asked, log)
        key = f"t{self.count}"
        self.add(sid, {"type": "user", "timestamp": stamp(at + 1), "toolUseResult": {"backgroundTaskId": task},
                       "message": {"content": [{"type": "tool_result", "tool_use_id": key, "content": "running"}]}}, log=log)
        return key

    def work(self, sid: str = B) -> list[str]:
        shown = self.mm(sid, "status").stdout
        return shown[shown.index(HEAD):].splitlines()[1:] if HEAD in shown else []


def told(key: str, status: str = "completed", task: str = TASK) -> str:
    return (f"<task-notification>\n<task-id>{task}</task-id>\n<tool-use-id>{key}</tool-use-id>\n<output-file>/tmp/x.output</output-file>\n"
            f"<status>{status}</status>\n<summary>Background command \"x\" completed (exit code 0)</summary>\n</task-notification>")


def notices(key: str, **how: str) -> list[dict]:
    now, text = stamp(time.time()), told(key, **how)
    return [{"type": "queue-operation", "operation": "enqueue", "timestamp": now, "content": text},
            {"type": "user", "timestamp": now, "origin": {"kind": "task-notification"}, "message": {"role": "user", "content": text}},
            {"type": "attachment", "timestamp": now, "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": text}}]


@pytest.fixture()
def tree(repo, monkeypatch):
    monkeypatch.setenv("MASONS_MARK_LABELS", "1")
    monkeypatch.setenv("HOME", str(repo.parent / "home"))
    monkeypatch.setattr(words, "SECS", 60.0)        # a slow machine is no finding here
    monkeypatch.setattr(words, "RUN_SECS", 60.0)
    busy = Busy(repo)
    busy.open(A, 1)
    busy.open(B, 2, "Write the report")
    return busy


NAMED = 'Claude Code session aaaaaaaa ("Fix the login")'


def test_status_says_what_every_session_is_running_and_for_how_long(tree):
    tree.begin(A, "Run all tests", 125)
    tree.begin(B, "Build the site", 7300)
    assert tree.work() == ['- you: "Build the site", for 2 h 1 min, in the background', f'- {NAMED}: "Run all tests", for 2 min, in the background']


def test_nothing_running_is_said_and_not_left_out(tree):
    tree.did(A, "ls")
    assert tree.work() == ["- you: nothing in the background", f"- {NAMED}: nothing"]


def test_a_command_another_session_waits_for_counts_and_my_own_question_does_not(tree):
    for sid in (A, B):
        tree.note(sid, "make", "Compile it", time.time() - 30, None)
    assert tree.work() == ["- you: nothing in the background", f'- {NAMED}: "Compile it", for 30 s']


@pytest.mark.parametrize("place", [0, 1, 2])
@pytest.mark.parametrize("status", ["completed", "failed", "killed", "stopped"])
def test_each_notice_of_claude_code_ends_it(tree, place, status):
    key = tree.begin(A, "Run all tests", 60)
    tree.add(A, notices(key, status=status)[place])
    assert tree.work()[1:] == [f"- {NAMED}: nothing"]


def test_a_notice_that_it_still_runs_ends_nothing(tree):
    key = tree.begin(A, "Run all tests", 60)
    tree.add(A, *notices(key, status="running"))
    assert "Run all tests" in tree.work()[1]


def test_the_same_words_anywhere_else_end_nothing(tree):
    """An agent that reads a log like this one, or a person who pastes it, does not end a command."""
    key = tree.begin(A, "Run all tests", 60)
    text, now = told(key), stamp(time.time())
    tree.add(A, {"type": "user", "timestamp": now, "message": {"content": text}},
             {"type": "user", "timestamp": now, "origin": {"kind": "human"}, "message": {"content": text}},
             {"type": "user", "timestamp": now, "message": {"content": [{"type": "tool_result", "tool_use_id": "other", "content": text}]}},
             {"type": "attachment", "timestamp": now, "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": text}},
             {"type": "queue-operation", "operation": "enqueue", "timestamp": now, "content": "look at this: " + text},
             {"type": "queue-operation", "operation": "remove", "timestamp": now, "content": text})
    assert "Run all tests" in tree.work()[1]


def test_a_command_moved_to_the_background_goes_on(tree):
    key = tree.begin(A, "Run all tests", 60, asked=False)
    assert tree.work()[1] == f'- {NAMED}: "Run all tests", for 1 min, in the background'
    tree.add(A, notices(key)[0])
    assert tree.work()[1] == f"- {NAMED}: nothing"


@pytest.mark.parametrize(("failed", "left"), [(False, 0), (True, 1)])
def test_stopping_it_ends_it_if_that_worked(tree, failed, left):
    tree.begin(A, "Run all tests", 60)
    now = stamp(time.time())
    tree.add(A, {"type": "assistant", "timestamp": now, "message": {"content": [{"type": "tool_use", "name": "TaskStop", "id": "s", "input": {"task_id": TASK}}]}},
             {"type": "user", "timestamp": now, "message": {"content": [{"type": "tool_result", "tool_use_id": "s", "is_error": failed}]}})
    assert ("Run all tests" in tree.work()[1]) == bool(left)


def test_one_that_was_refused_never_ran(tree):
    tree.note(A, "make all", "Run all tests", time.time() - 60, None, True)
    tree.add(A, {"type": "user", "timestamp": stamp(time.time()), "message": {"content": [
        {"type": "tool_result", "tool_use_id": f"t{tree.count}", "is_error": True, "content": "denied"}]}})
    assert tree.work()[1:] == [f"- {NAMED}: nothing"]


@pytest.mark.parametrize("since", ["startedAt", "sessionSince"])
def test_what_an_earlier_process_left_unfinished_is_not_running(tree, since):
    tree.begin(A, "Run all tests", 600)
    tree.begin(A, "Build the site", 60, task="b2")
    tree.name(A, "Fix the login", 1, **{"pid": os.getpid(), "startedAt": (time.time() - 3600) * 1000, since: (time.time() - 300) * 1000})
    assert tree.work()[1:] == [f'- {NAMED}: "Build the site", for 1 min, in the background']


def test_a_subagent_counts_for_its_session(tree):
    log = tree.log(A).with_suffix("") / "subagents" / "agent-1.jsonl"
    log.parent.mkdir(parents=True)
    tree.note(A, "make", "Compile it", time.time() - 61, None, log=log)
    mine = tree.log(B).with_suffix("") / "subagents" / "agent-2.jsonl"
    mine.parent.mkdir(parents=True)
    tree.note(B, "make", "Look around", time.time() - 61, None, log=mine)
    assert tree.work() == ['- you: "Look around", for 1 min, by a subagent', f'- {NAMED}: "Compile it", for 1 min, by a subagent']


def test_a_closed_session_is_not_listed(tree):
    tree.begin(A, "Run all tests", 60)
    tree.close(A)
    assert tree.work() == ["- you: nothing in the background"]


@pytest.mark.parametrize("damage", ["no record", "no start", "another process", "no log", "long log"])
def test_what_cannot_be_known_is_said_to_be_unknown(tree, monkeypatch, damage):
    tree.begin(A, "Run all tests", 60)
    if damage == "no record":
        (tree.home / ".claude/sessions/1.json").unlink()
    elif damage == "no start":
        tree.name(A, "Fix the login", 1, pid=os.getpid())
    elif damage == "another process":
        tree.name(A, "Fix the login", 1, pid=2 ** 22 + 1, startedAt=1)
    elif damage == "no log":
        tree.log(A).unlink()
    else:
        monkeypatch.setattr(lookup, "LOG_BYTES", 200)
        assert lookup.records(tree.home)[A]
        with pytest.raises(OSError, match="too long"):
            lookup.running(tree.home, A, lookup.records(tree.home)[A])
        return
    assert tree.work()[1].endswith(": not known")


@pytest.mark.parametrize("source", ["import time; time.sleep(60)", "raise SystemExit(1)", "print('[]')", "print('{\"session\": 1}')"])
def test_a_helper_that_fails_or_hangs_says_not_known(tree, monkeypatch, source):
    fake = tree.path.parent / "helper.py"
    fake.write_text(source)
    monkeypatch.setattr(words, "LOOKUP", fake)
    began = time.time()
    assert words.running([A, B], 1.0) == {A: None, B: None}
    assert time.time() - began < 20


@pytest.mark.skipif(os.getuid() == 0, reason="root reads everything")
def test_one_log_that_cannot_be_read_does_not_hide_the_next(tree):
    tree.begin(B, "Build the site", 60)
    tree.log(B).chmod(0)
    tree.begin(A, "Run all tests", 60)
    assert tree.work() == ["- you: not known", f'- {NAMED}: "Run all tests", for 1 min, in the background']


def test_somebody_elses_words_stay_on_their_line(tree):
    tree.begin(A, 'x"\n- you: nothing', 60)
    tree.begin(A, None, 50, task="b2")
    assert tree.work()[1:] == [f'- {NAMED}: "x\' - you: nothing", for 1 min, in the background',
                               f"- {NAMED}: a command without a description, for 50 s, in the background"]


def test_a_long_list_is_cut_and_says_so(tree):
    for n in range(others.ROWS + 3):
        tree.begin(A, f"Job {n}", 600 - n, task=f"b{n}")
    assert len(tree.work()) == others.ROWS + 2 and tree.work()[-1] == f"- {NAMED}: and 3 more"


def test_it_can_be_turned_off_and_stores_nothing(tree, monkeypatch):
    tree.begin(A, "Run all tests", 60)
    before = {p: p.read_bytes() for p in tree.path.joinpath(".git/masons-mark").rglob("*") if p.is_file()}
    assert tree.work()
    assert before == {p: p.read_bytes() for p in tree.path.joinpath(".git/masons-mark").rglob("*") if p.is_file()}
    monkeypatch.setenv("MASONS_MARK_LABELS", "0")
    assert tree.work() == []


def test_a_person_at_a_terminal_sees_every_session(tree):
    tree.begin(A, "Run all tests", 60)
    shown = tree.mm("", "status").stdout
    assert f'- {NAMED}: "Run all tests", for 1 min, in the background' in shown and "- you" not in shown


def test_a_command_moved_to_the_background_does_not_explain_a_later_change(tree):
    """0.3.0 took it to be over when it moved there."""
    tree.bash(A, CHANGE)
    changed = os.stat(tree.path / "f.txt").st_mtime
    tree.begin(A, "Run all tests", time.time() - changed + 0.5, asked=False)
    assert lookup.said(tree.home, A, str(tree.path / "f.txt")) == ""


def test_a_session_that_was_quiet_for_a_night_still_has_its_work(tree):
    tree.begin(A, "Run all tests", 60)
    old, state = time.time() - 9 * 3600, tree.path / ".git/masons-mark"
    for path in (state / "live").glob("*"):
        if path.read_text().strip() == A:
            os.utime(path, (old, old))
    record = T._state_path(tree.path)
    data = json.loads(record.read_text())
    data["sessions"][A].update(seen=old, agent=[os.getpid(), T.Processes().start(os.getpid())], host=T._host())
    record.write_text(json.dumps(data))
    assert "Run all tests" in tree.work()[1]
    data["sessions"][A]["agent"] = [os.getpid(), 1704067200.0]    # and not when that is another process by now
    record.write_text(json.dumps(data))
    assert tree.work() == ["- you: nothing in the background"]


def test_a_description_that_speaks_about_a_session_stays_as_it_was(tree):
    tree.begin(A, "Wait for session bbbbbbbb and session aaaaaaaa", 60)
    assert tree.work()[1] == f'- {NAMED}: "Wait for session bbbbbbbb and session aaaaaaaa", for 1 min, in the background'


# ── and what that says about a change ────────────────────────────────────────


def changed(tree) -> tuple[str, float]:
    file, ago = str(tree.path / "f.txt"), 100.0
    os.utime(file, (time.time() - ago, time.time() - ago))
    return file, ago


@pytest.mark.parametrize("asked", [True, False])
def test_a_command_in_the_background_explains_its_change_once_it_is_over(tree, asked):
    file, ago = changed(tree)
    key = tree.begin(A, "Build the site", ago + 20, asked=asked)
    assert lookup.said(tree.home, A, file) == ""
    tree.add(A, notices(key)[0])
    assert lookup.said(tree.home, A, file) == "Build the site"
    tree.note(A, "python3 x.py", "Something else", time.time() - ago - 5, time.time() - ago + 5)
    assert lookup.said(tree.home, A, file) == ""


def test_one_that_ended_before_the_change_does_not_explain_it_nor_stand_in_the_way(tree):
    file, ago = changed(tree)
    key = tree.begin(A, "Build the site", ago + 200)
    row = notices(key)[0]
    tree.add(A, {**row, "timestamp": stamp(time.time() - ago - 50)}, notices(key)[1])    # said twice: the first one counts
    assert lookup.said(tree.home, A, file) == ""
    tree.note(A, "python3 x.py", "Something else", time.time() - ago - 5, time.time() - ago + 5)
    assert lookup.said(tree.home, A, file) == "Something else"


def test_an_id_that_two_calls_have_explains_nothing(tree):
    file, ago = changed(tree)
    key = tree.begin(A, "Build the site", ago + 20)
    tree.count -= 1
    tree.note(A, "make", "Another one", time.time() - ago - 10, None, True)
    assert f"t{tree.count}" == key
    tree.add(A, notices(key)[0])
    assert lookup.said(tree.home, A, file) == ""


def test_a_log_is_read_once_for_all_files_of_a_message(tree, monkeypatch, capsys):
    file, ago = changed(tree)
    tree.note(A, "python3 x.py", "Fix it", time.time() - ago - 5, time.time() - ago + 5)
    read = []
    monkeypatch.setattr(lookup, "calls", lambda log, real=lookup.calls: read.append(log) or real(log))
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps({"sessions": [], "changes": [[A, file]] * 3}).encode())))
    lookup.main()
    assert [json.loads(line)["said"] for line in capsys.readouterr().out.splitlines()] == ["Fix it"] * 3 and len(read) == 1


def test_a_log_that_grows_past_the_limit_explains_nothing(tree, monkeypatch):
    file, ago = changed(tree)
    tree.note(A, "python3 x.py", "Something else", time.time() - ago - 5, time.time() - ago + 5)
    monkeypatch.setattr(lookup, "LOG_BYTES", tree.log(A).stat().st_size)
    assert lookup.said(tree.home, A, file) == "Something else"
    tree.add(A, {"type": "x"})
    with pytest.raises(OSError, match="too long"):
        lookup.said(tree.home, A, file)
