"""What every session is running, for `masons-mark status`. Read from Claude Code's own log, and never a reason to refuse."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from masons_mark import ledger as L
from masons_mark import lookup, others, words
from masons_mark import turns as T
from test_words import CHANGE, Logged, stamp

from conftest import A, B

HEAD = "Commands that have not ended (this does not say whether they get anywhere):"
TASK = "b1cd2ef3g"


class Busy(Logged):
    """Sessions that are open, in this process, since three hours ago."""

    def open(self, sid: str, n: int, name: str = "Fix the login", **more: object) -> None:
        self.name(sid, name, n, **{"pid": os.getpid(), "startedAt": (time.time() - 10800) * 1000, "cwd": str(self.path), **more})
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
        lines = shown[shown.index(HEAD):].splitlines()[1:] if HEAD in shown else []
        return [re.sub(r"(for \d)\d s", r"\g<1>0 s", line) for line in lines]     # a machine that is a few seconds slower is no finding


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
    assert tree.work() == ["- you: nothing in the background", f'- {NAMED}: "Compile it", for 30 s (or it still waits for permission)']


def test_one_in_the_background_that_nobody_allowed_yet_is_not_said_to_run_there(tree):
    tree.note(A, "make", "Compile it", time.time() - 600, None, True)
    assert tree.work()[1] == f'- {NAMED}: "Compile it", for 10 min (or it still waits for permission)'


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
    file = str(tree.path / "f.txt")     # nor does it explain what somebody else changed while it waited for permission
    os.utime(file, (time.time() - 30, time.time() - 30))
    assert lookup.said(tree.home, A, file) == ""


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
    waits = " (or it still waits for permission)"
    assert tree.work() == [f'- you: "Look around", for 1 min, by a subagent{waits}', f'- {NAMED}: "Compile it", for 1 min, by a subagent{waits}']


def test_a_closed_session_is_not_listed(tree):
    tree.begin(A, "Run all tests", 60)
    tree.close(A)
    assert tree.work() == ["- you: nothing in the background"]


@pytest.mark.parametrize("damage", ["no record", "no start", "another process", "no log", "only a subagent's log", "half a line", "a damaged line", "a damaged first line", "a call without an id", "one id twice", "long log"])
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
    elif damage == "only a subagent's log":
        log = tree.log(A).with_suffix("") / "subagents" / "agent-1.jsonl"
        log.parent.mkdir(parents=True)
        tree.note(A, "make", "Compile it", 1000, 1005, log=log)
        tree.log(A).unlink()
    elif damage in ("half a line", "a damaged line"):
        with tree.log(A).open("a") as file:
            file.write('{"type": "assistant", "message": {"content": [{"type": "tool_use", "na' + "\n" * (damage == "a damaged line"))
    elif damage in ("a damaged first line", "a call without an id"):    # there is no time before it, or one of an earlier process
        whole = damage == "a call without an id"
        first = {"type": "assistant", "timestamp": stamp(time.time() - 5), "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}
        for old in ("", json.dumps({"type": "assistant", "timestamp": stamp(1000), "message": {"content": [{"type": "tool_use", "name": "Read", "id": "o", "input": {}}]}}) + "\n"):
            tree.log(A).write_text(old + json.dumps(first)[:None if whole else -9] + "\n")
            assert tree.work()[1].endswith(": not known")
    elif damage == "one id twice":
        tree.count -= 1
        tree.note(A, "make", "Compile it", time.time() - 50, None)
    else:
        monkeypatch.setattr(lookup, "LOG_BYTES", 200)
        assert lookup.records(tree.home)[A]
        with pytest.raises(OSError, match="too long"):
            lookup.running(tree.home, A, lookup.records(tree.home)[A])
        return
    assert tree.work()[1].endswith(": not known")


@pytest.mark.parametrize("rest", ["", "\n"])
def test_a_last_line_that_is_only_begun_may_be_a_command(tree, rest):
    """Claude Code is writing it: nothing in it says yet what it will be. Written to its end, it is an ordinary line."""
    with tree.log(A).open("a") as file:
        file.write(json.dumps({"type": "user", "timestamp": stamp(time.time()), "message": {"content": "hello"}}) + rest)
    assert tree.work()[1] == f"- {NAMED}: " + ("nothing" if rest else "not known")


def test_a_damaged_line_between_others_may_be_a_command(tree):
    with tree.log(A).open("a") as file:
        file.write('{"type": "assistant", "message": {"content": [{"type": "tool_use", "na\n')
    tree.note(A, "ls", "Look around", time.time() - 5, time.time() - 4)
    assert tree.work()[1] == f"- {NAMED}: not known"


def test_when_two_calls_have_one_id_its_notice_does_not_say_which_is_over(tree):
    key = tree.begin(A, "Run all tests", 60)
    tree.count -= 1
    tree.begin(A, "Build the site", 50, task="b2")
    tree.add(A, notices(key)[0])
    assert tree.work()[1] == f"- {NAMED}: not known"


def test_a_line_that_was_damaged_before_the_session_was_opened_again_does_not_matter(tree):
    with tree.log(A).open("a") as file:
        file.write('{"tool_use" \n' + json.dumps({"timestamp": stamp(1000), "type": "tool_use"}) + "\n")
    tree.begin(A, "Run all tests", 60)
    assert "Run all tests" in tree.work()[1]


def alive(tree, sid: str) -> Path:
    """The file whose time says when this session was last heard of."""
    return next(p for p in (L.state_root(tree.path) / "live").iterdir() if p.read_text().strip() == sid)


def linked(tree) -> Path:
    other = tree.path.parent / "linked"
    subprocess.run(["git", "-C", str(tree.path), "worktree", "add", "-q", "-b", "other", str(other)], check=True)
    return other


def test_a_session_in_another_working_tree_of_the_repository_is_not_listed(tree):
    """Sessions of all working trees of a repository leave their sign of life in one folder."""
    other, c = linked(tree), "cccccccc-0000-4000-8000-000000000003"
    tree.name(c, "Elsewhere", 3, pid=os.getpid(), startedAt=time.time() * 1000, cwd=str(other))
    tree.begin(c, "Deploy it", 60)
    (L.state_root(tree.path) / "live" / "c").write_text(c)
    assert "Deploy it" not in "".join(tree.work()) and "cccccccc" not in "".join(tree.work())
    tree.name(c, "Elsewhere", 3, pid=os.getpid(), startedAt=time.time() * 1000)
    assert '- Claude Code session cccccccc ("Elsewhere"): not known' in tree.work()      # when nothing says where it works, that is said
    (tree.home / ".claude/sessions/3.json").unlink()
    assert "- Claude Code session cccccccc: not known" in tree.work()


def test_a_working_tree_inside_this_one_is_another_one(tree):
    inner = tree.path / "inner"
    subprocess.run(["git", "-C", str(tree.path), "worktree", "add", "-q", "-b", "inner", str(inner)], check=True)
    assert [others._works_in(tree.path, f) for f in (str(tree.path), str(tree.path / "src"), str(inner), "/", None)] == [True, True, False, False, None]


def test_the_check_of_messages_gets_the_answer_it_always_got(tree, monkeypatch, capsys):
    """An answer has a limit. What only the list needs must not push a session out of it."""
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b'{"open": true}')))
    lookup.main()
    assert [set(json.loads(line)) for line in capsys.readouterr().out.splitlines()] == [{"session", "name", "derived"}] * 2


@pytest.mark.parametrize("started", [0, -10800])
def test_a_session_nobody_heard_of_for_days_is_found_by_its_process(tree, monkeypatch, started):
    tree.name(A, "Fix the login", 1, pid=os.getpid(), cwd=str(tree.path / "src"), startedAt=(time.time() + started) * 1000)
    tree.begin(A, "Serve the site", 0)
    (tree.path / "src").mkdir(exist_ok=True)
    alive(tree, A).unlink()
    record = T._state_path(tree.path)
    data = json.loads(record.read_text())
    del data["sessions"][A]
    record.write_text(json.dumps(data))
    assert ("Serve the site" in "".join(tree.work())) == (started == 0)     # a later process with its number is not it
    monkeypatch.setattr(words, "_spent", 1000.0)    # the same in this process, when the names took all their time
    assert ("Serve the site" in others.running(tree.path, B)) == (started == 0)


def test_the_processes_are_compared_once_and_not_for_every_session(tree, monkeypatch):
    seen = []
    monkeypatch.setattr(others, "_closed", lambda state, procs, real=others._closed: seen.append(1) or real(state, procs))
    others.running(tree.path, B)
    assert len(seen) == 1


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
    def stored() -> dict:
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in L.state_root(tree.path).rglob("*") if p.is_file()}
    before = stored()
    assert before and tree.work()
    assert before == stored()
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
    old = time.time() - 9 * 3600
    os.utime(alive(tree, A), (old, old))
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


def test_a_log_that_is_too_long_is_not_read_at_all(tree, monkeypatch):
    file, ago = changed(tree)
    tree.note(A, "python3 x.py", "Fix it", time.time() - ago - 5, time.time() - ago + 5)
    monkeypatch.setattr(lookup, "LOG_BYTES", 10)
    monkeypatch.setattr(lookup, "calls", lambda log: pytest.fail("it was read"))
    assert lookup.said(tree.home, A, file) == ""


def test_a_log_that_grows_past_the_limit_explains_nothing(tree, monkeypatch):
    file, ago = changed(tree)
    tree.note(A, "python3 x.py", "Something else", time.time() - ago - 5, time.time() - ago + 5)
    monkeypatch.setattr(lookup, "LOG_BYTES", tree.log(A).stat().st_size)
    assert lookup.said(tree.home, A, file) == "Something else"
    tree.add(A, {"type": "x"})
    assert lookup.said(tree.home, A, file) == ""
    with pytest.raises(OSError, match="too long"):      # also when it grew after its size was looked at
        lookup.calls(tree.log(A))
