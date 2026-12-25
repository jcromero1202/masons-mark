"""Who a message says a session is, and what it said it was doing. None of it may cost a decision."""

from __future__ import annotations

import fcntl
import io
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from masons_mark import cli, lookup, words
from masons_mark import ledger as L
from masons_mark import turns as T
from test_turns import C, Shared

from conftest import A, B, as_session, mm

CHANGE = "perl -pi -e 's/^line 3$/line 3 by A/' f.txt"
OTHER = "perl -pi -e 's/^line 9$/line 9 by B/' f.txt"
NAMED = 'Claude Code session aaaaaaaa ("Fix the login")'


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")


class Logged(Shared):
    """Sessions of Claude Code: each has a log in the home folder, and a call is written there with its description."""

    @property
    def home(self) -> Path:
        return Path(os.environ["HOME"])

    def log(self, sid: str) -> Path:
        path = self.home / ".claude" / "projects" / "p" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def note(self, sid: str, command: str, why: object, began: float, ended: float | None, behind: bool = False, log: Path | None = None,
             tool: str = "Bash") -> None:
        self.count += 1
        key, given = f"t{self.count}", {"command": command, "description": why, "run_in_background": behind}
        rows = [{"type": "assistant", "timestamp": stamp(began),
                 "message": {"content": [{"type": "text", "text": "x"}, {"type": "tool_use", "name": tool, "id": key, "input": given}]}}]
        if ended is not None:
            rows.append({"type": "user", "timestamp": stamp(ended), "message": {"content": [{"type": "tool_result", "tool_use_id": key}]}})
        with (log or self.log(sid)).open("a") as file:
            file.write("".join(json.dumps(r) + "\n" for r in rows))

    def did(self, sid: str, command: str, why: object = "Fix the third line") -> str:
        began = time.time() - 0.01
        answer = self.bash(sid, command)
        self.note(sid, command, why, began, time.time() + 0.01)
        return answer

    def name(self, sid: str, name: object, n: int = 0, **more: object) -> Path:
        path = self.home / ".claude" / "sessions" / f"{n}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"sessionId": sid, "name": name, **more}))
        os.utime(path, (1000 + n, 1000 + n))
        return path


@pytest.fixture()
def tree(repo, monkeypatch):
    monkeypatch.setenv("MASONS_MARK_LABELS", "1")
    monkeypatch.setenv("HOME", str(repo.parent / "home"))
    monkeypatch.setattr(words, "SECS", 60.0)        # a slow machine is no finding here
    return Logged(repo)


def row(text: str) -> str:
    return next(line for line in text.split("\n") if "f.txt" in line)


# ── what is shown ────────────────────────────────────────────────────────────


def test_a_refusal_says_who_it_is_and_what_it_said_it_was_doing(tree):
    tree.name(A, "Fix the login")
    tree.did(A, CHANGE)
    refused = tree.bash(B, OTHER)
    assert refused.startswith("DENY")
    assert row(refused) == f'f.txt is being changed by {NAMED}. It said: "Fix the third line"'
    assert "claim --from aaaaaaaa f.txt" in refused


def test_status_commit_claim_and_wait_say_it_too(tree):
    tree.name(A, "Fix the login")
    tree.did(A, CHANGE)
    assert f'- f.txt: changed through the shell by {NAMED}. It said: "Fix the third line"' in tree.mm(B, "status").stdout
    refused = tree.commit(B, "f.txt")
    assert refused.returncode == 5 and f'  f.txt: changed through the shell by {NAMED}. It said: "Fix the third line"' in refused.stderr
    waited = tree.mm(B, "wait", "--timeout", "1", "f.txt")
    assert waited.returncode == 4 and NAMED in waited.stdout
    claimed = tree.mm(B, "claim", "f.txt")
    assert claimed.returncode == 1 and NAMED in claimed.stderr
    (tree.path / "x").write_text("")
    tree.path.joinpath("x").unlink()
    tree.run("git add f.txt")
    guarded = tree.mm(B, "guard-staged")
    assert guarded.returncode == 1 and guarded.stdout == "refuse\n" and f'by {NAMED}. It said: "Fix the third line"' in guarded.stderr


def test_codex_and_unknown_sessions(tree):
    day = tree.home / ".codex" / "sessions" / "2030" / "01" / "02"
    day.mkdir(parents=True)
    (day / f"rollout-2030-01-02T03-04-05-{C}.jsonl").write_text("{}\n")
    text = f"{L.session_label(C)}, {L.session_label(B)}, {L.session_label('me')} and {L.session_label(L.UNKNOWN)}"
    assert words.dress(text) == "Codex session cccccccc, session bbbbbbbb, session me and an unknown origin"


def test_labels_off_shows_the_id_and_starts_nothing(tree, monkeypatch):
    tree.name(A, "Fix the login")
    tree.did(A, CHANGE)
    monkeypatch.setenv("MASONS_MARK_LABELS", "0")
    monkeypatch.setattr(words, "_ask", None)
    assert row(tree.bash(B, OTHER)) == "f.txt is being changed by session aaaaaaaa."


@pytest.mark.parametrize("name, more", [("proj-1f", {"nameSource": "derived"}), (None, {}), (["x"], {}), (" \n ", {}), ("x" * 70_000, {})])
def test_without_a_usable_name_there_is_the_id(tree, name, more):
    tree.log(A)
    tree.name(A, name, **more)
    assert words.dress(L.session_label(A)) == "Claude Code session aaaaaaaa"


def test_the_newest_name_counts_and_damaged_files_are_passed_over(tree):
    folder = tree.name(A, "Old", 1).parent
    tree.name(A, "New", 5)
    tree.name(A, "Older", 0)
    for n, text in enumerate(("{", "[]", "null", "[" * 50_000, '{"sessionId": ["x"], "name": "x"}')):
        (folder / f"bad{n}.json").write_text(text)
    (folder / "folder.json").mkdir()
    os.mkfifo(folder / "pipe.json")
    assert words.dress(L.session_label(A)) == 'Claude Code session aaaaaaaa ("New")'


@pytest.mark.parametrize("given, shown", [
    ('Say "yes"\nto it', "Say 'yes' to it"), ("\x1b[2J\u202eabc\x00", "[2J abc"), ("w" * 500, "w" * 117 + "..."),
    ("session bbbbbbbb", "session bbbbbbbb"), ("{} {0} \\1", "{} {0} \\1")])
def test_somebody_elses_words_stay_inside_their_quotes(tree, given, shown):
    tree.did(A, CHANGE, given)
    tree.name(A, given)
    L.session_label(B)
    got = row(tree.bash(B, OTHER))
    assert got.endswith(f'. It said: "{shown}"')
    assert got.startswith(f'f.txt is being changed by Claude Code session aaaaaaaa ("{words.one_line(given, 60)}").')


def test_an_id_two_sessions_share_stands_for_neither(tree):
    twin = A[:8] + "-9999-4999-8999-999999999999"
    tree.name(A, "One")
    assert L.session_label(A) == L.session_label(twin) == "session aaaaaaaa"
    assert words.dress("by session aaaaaaaa") == "by session aaaaaaaa"


def test_only_a_whole_id_is_replaced(tree):
    tree.name(A, "One")
    plain = L.session_label(A)
    assert words.dress(f"{plain}, {plain}1, my{plain}, {plain}-x") == f'Claude Code {plain} ("One"), {plain}1, my{plain}, {plain}-x'


def test_a_file_that_is_called_like_a_session_keeps_its_name(tree):
    tree.name(A, "One")
    plain = L.session_label(A)
    for name in (f"{plain}.txt", f"docs/{plain}", f"{plain}/a", f"'{plain}'"):
        assert words.dress(f"wait {name} by {plain}.") == f'wait {name} by Claude Code {plain} ("One").'


def test_a_command_to_paste_keeps_its_file_names(tree):
    tree.name(A, "One")
    plain = L.session_label(A)
    for command in ("masons-mark wait", "git diff HEAD --"):
        text = f"It is with {plain}. Run `{command} 'my {plain} notes'`"
        assert words.dress(text) == text.replace(plain, f'Claude Code {plain} ("One")', 1)


# ── which command it was ─────────────────────────────────────────────────────


def said(tree) -> str:
    return lookup.said(tree.home, A, str(tree.path / "f.txt"))


def at(tree, when: float) -> None:
    os.utime(tree.path / "f.txt", (when, when))


def test_only_the_command_that_ran_when_the_file_changed_counts(tree):
    for n, why in enumerate(("Before", "During", "After")):
        tree.note(A, "sed -i s/a/b/ f.txt", why, 1000 + 10 * n, 1005 + 10 * n)
    for when, why in ((1002, "Before"), (1012, "During"), (1022, "After"), (999, ""), (1007, ""), (1030, "")):
        at(tree, when)
        assert said(tree) == why


def test_of_commands_that_ran_together_none_is_quoted(tree):
    at(tree, 1002)
    tree.note(A, "python3 build.py", "Build it", 1000, 1005)
    assert said(tree) == "Build it"
    tree.note(A, "cat other/f.txt", "Read another file", 1001, 1004)
    assert said(tree) == ""
    at(tree, 1005)
    assert said(tree) == "Build it"


def test_an_id_that_two_calls_have_explains_nothing(tree):
    at(tree, 1002)
    tree.note(A, "sed -i s/a/b/ f.txt", "First", 1000, 1005)
    tree.count -= 1
    tree.note(A, "sed -i s/c/d/ f.txt", "Second", 1020, 1025)
    assert said(tree) == ""
    at(tree, 1022)
    assert said(tree) == ""


def test_a_command_in_the_background_may_still_write(tree):
    at(tree, 1050)
    tree.note(A, "sed -i s/a/b/ f.txt", "Now", 1049, 1051)
    assert said(tree) == "Now"
    tree.note(A, "sleep 40; sed -i s/a/b/ f.txt", "Later", 1000, 1001, behind=True)
    assert said(tree) == ""


@pytest.mark.parametrize("behind, ended", [(True, 1001), (False, None)])
def test_a_server_left_running_does_not_explain_an_edit(tree, behind, ended):
    """Nor does it explain a change by something that is in no log."""
    at(tree, 1050)
    tree.note(A, "npm run dev", "Start the server", 1000, ended, behind=behind)
    assert said(tree) == ""
    tree.note(A, "", None, 1049, 1051, tool="Edit")
    assert said(tree) == ""


def test_a_command_beside_another_tool_is_not_quoted(tree):
    at(tree, 1002)
    tree.note(A, "python3 build.py", "Build it", 1000, 1005)
    tree.note(A, "", None, 1001, 1003, tool="Write")
    assert said(tree) == ""


def test_a_subagent_that_is_still_at_work_counts(tree):
    """Its log says nothing between the start and the end of a call, so the log is older than the change."""
    tree.note(A, "", None, 1000, None, tool="Agent")
    tree.note(A, "cat g.txt", "Read something", 1049, 1051)
    at(tree, 1050)
    assert said(tree) == "Read something"
    log = tree.log(A).with_suffix("") / "subagents" / "agent-1.jsonl"
    log.parent.mkdir(parents=True)
    tree.note(A, "python3 build.py", "Build it", 1040, None, log=log)
    os.utime(log, (1040, 1040))
    assert said(tree) == ""


@pytest.mark.parametrize("why", [None, 7, ["x"]])
def test_a_command_without_a_description_is_not_skipped(tree, why):
    at(tree, 1002)
    tree.note(A, "sed -i s/a/b/ f.txt", "Fix it", 1000, 1005)
    tree.note(A, "sed -i s/c/d/ f.txt", why, 1000, 1005)
    assert said(tree) == ""


@pytest.mark.parametrize("behind, ended", [(True, 1001), (False, None)])
def test_with_a_server_left_running_nothing_is_certain(tree, behind, ended):
    at(tree, 1050)
    tree.note(A, "python3 numbers.py", "Run the numbers", 1049, 1051)
    assert said(tree) == "Run the numbers"
    tree.note(A, "npm run dev", "Start the server", 1000, ended, behind=behind)
    assert said(tree) == ""


def test_a_command_without_a_description_ends_too(tree):
    tree.note(A, "ls", None, 1000, 1005)
    tree.note(A, "sed -i s/a/b/ f.txt", "Fix it", 1010, 1015)
    at(tree, 1012)
    assert said(tree) == "Fix it"


def test_an_id_with_a_pattern_in_it_finds_only_its_own_log(tree):
    tree.log(A)
    assert lookup.logs(tree.home, "*") == [] and lookup.logs(tree.home, A) == [tree.log(A)]


def test_a_subagent_has_a_log_of_its_own(tree):
    at(tree, 1002)
    log = tree.log(A).with_suffix("") / "subagents" / "agent-1.jsonl"
    log.parent.mkdir(parents=True)
    tree.note(A, "sed -i s/a/b/ f.txt", "By a helper", 1000, 1005, log=log)
    assert said(tree) == "By a helper"


def test_a_damaged_log_is_read_as_far_as_it_goes(tree, monkeypatch):
    at(tree, 1002)
    with tree.log(A).open("ab") as log:
        for line in (b"{", b"\xff\xfe", b"[1]", b'{"type": "assistant", "message": 3, "timestamp": "x"}', b"[" * 50_000):
            log.write(line + b' "tool_use"\n')
    tree.note(A, "sed -i s/a/b/ f.txt", "Fix it", 1000, 1005)
    assert said(tree) == "Fix it"
    monkeypatch.setattr(lookup, "LOG_BYTES", 40)
    with pytest.raises(OSError, match="too long"):
        said(tree)


def test_from_a_log_that_is_not_read_to_its_end_nothing_is_quoted(tree, monkeypatch):
    at(tree, 1002)
    tree.note(A, "python3 build.py", "Build it", 1000, 1005)
    monkeypatch.setattr(lookup, "LOG_BYTES", tree.log(A).stat().st_size)
    assert said(tree) == "Build it"
    tree.note(A, "python3 other.py", "Something else", 1001, 1004)
    with pytest.raises(OSError, match="too long"):
        said(tree)


def test_a_change_with_the_edit_tool_is_not_explained_by_an_older_command(tree):
    tree.did(A, CHANGE)
    time.sleep(0.05)
    tree.edit(A, 5, "A")
    assert "It said" not in tree.bash(B, OTHER)


# ── it costs no decision ─────────────────────────────────────────────────────


def helper(tree, monkeypatch, source: str) -> None:
    path = tree.path.parent / "helper.py"
    path.write_text(source)
    monkeypatch.setattr(words, "LOOKUP", path)


BROKEN = ["raise SystemExit(3)", "print('{')", "print('[1]')", "print('{}')", "import os; os.close(1)", "import sys; sys.stdout.write('x' * 10**6)",
          'print(\'{"session": 3, "agent": 3, "name": 3}\')', 'print(\'{"change": 99, "said": "x"}\')', "import os; os.kill(os.getpid(), 9)",
          f'print(\'{{"session": "{A}", "agent": "x\\\\ny", "name": "n"}}\')', f"""print('{{"session": "x", "agent": "", "name": ""}}\\n' * 10_000 + '{{"session": "{A}", "agent": "Codex", "name": "n"}}')"""]


@pytest.mark.parametrize("source", BROKEN)
def test_a_helper_that_fails_leaves_the_message_as_it_was(tree, monkeypatch, source):
    tree.did(A, CHANGE)
    helper(tree, monkeypatch, source)
    assert row(tree.bash(B, OTHER)) == "f.txt is being changed by session aaaaaaaa."


def test_a_helper_that_cannot_start_leaves_the_message_as_it_was(tree, monkeypatch):
    tree.did(A, CHANGE)
    monkeypatch.setattr(sys, "executable", "/nonexistent")
    assert row(tree.bash(B, OTHER)) == "f.txt is being changed by session aaaaaaaa."


def test_what_was_answered_in_time_is_used(tree, monkeypatch):
    monkeypatch.setattr(words, "SECS", 2.0)
    tree.did(A, CHANGE)
    helper(tree, monkeypatch, f"""import time
print('{{"session": "{A}", "agent": "Codex", "name": "n"}}', flush=True)
print('{{"cha', end="", flush=True)
time.sleep(600)""")
    assert row(tree.bash(B, OTHER)) == 'f.txt is being changed by Codex session aaaaaaaa ("n").'


def test_a_home_folder_that_hangs_holds_nobody_up(tree, monkeypatch):
    """The first one waits a moment for the words, once, with the turn record free; the others are refused meanwhile."""
    monkeypatch.setattr(words, "SECS", 2.0)
    tree.did(A, CHANGE)
    helper(tree, monkeypatch, "import time; time.sleep(600)")
    began, busy = time.monotonic(), []
    real = words._ask

    def ask(question, secs):
        def other():
            start = time.monotonic()
            with T._locked(tree.path, 0.5):
                busy.append(time.monotonic() - start)
        look = threading.Thread(target=other)
        look.start()
        look.join()
        return real(question, secs)
    monkeypatch.setattr(words, "_ask", ask)
    assert row(tree.bash(B, OTHER)) == "f.txt is being changed by session aaaaaaaa."
    assert tree.bash(C, OTHER).startswith("DENY")
    assert len(busy) == 1 and time.monotonic() - began < 30


def test_a_decision_reads_nothing_in_the_home_folder_for_its_words(tree, monkeypatch):
    """0.2.0 looked for the transcript of the other session while it held the lock."""
    tree.did(A, CHANGE)
    tree.log(B)
    monkeypatch.setattr(words, "_ask", lambda question, secs: [])
    seen, real = [], os.scandir
    monkeypatch.setattr(os, "scandir", lambda path=".": (seen.append(str(path)), real(path))[1])
    assert tree.bash(B, OTHER).startswith("DENY")
    assert T.guard_staged(tree.path, B) == 0
    assert not [p for p in seen if ".claude" in p or ".codex" in p]


def test_nobody_waits_for_a_lock_while_words_are_looked_up(tree, monkeypatch, capfd):
    """Every message that names a session, of every command, with the locks of the real files."""
    tree.name(A, "Fix the login")
    tree.did(A, CHANGE)
    tree.edit(B, 9, "B", "f.txt")
    tree.run("git add f.txt")
    asked, real = [], words._ask

    def ask(question, secs):
        for path in (*L.state_root(tree.path).rglob("*.lock"), *(tree.path / ".git").glob("*.lock")):
            with path.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        asked.append(question)
        return real(question, secs)
    monkeypatch.setattr(words, "_ask", ask)
    monkeypatch.setenv("MASONS_MARK_SESSION", B)
    monkeypatch.chdir(tree.path)
    (tree.path / "g.txt").write_text("one\ntwo\n")
    for args, code in ((["commit", "-m", "x", "--", "f.txt"], 5), (["claim", "f.txt"], 1), (["guard-staged"], 1),
                       (["wait", "--timeout", "1", "f.txt"], 4), (["status"], 0)):
        for remembered in (L.NAMED, L.WROTE, words._agents):
            remembered.clear()
        before = len(asked)
        assert cli.main(args) == code, args
        out = capfd.readouterr()
        assert NAMED in out.out + out.err and len(asked) > before, args


def test_every_lock_counts_as_held(tree):
    assert not L.is_held()
    with T._locked(tree.path):
        assert L.is_held()
    with L._FileState(tree.path, "f.txt"):
        assert L.is_held()
    assert not L.is_held()


def test_a_file_that_two_sessions_wrote_is_explained_by_neither(tree):
    state = {"turns": {"f.txt": {"shell": {A: 1.0, C: 2.0}}}}
    L.WROTE.clear()
    assert T._wrote("both", tree.path, state, "f.txt", [A, C]) == "both" and not L.WROTE
    assert T._wrote("one", tree.path, state, "f.txt", [A]) == "one" and list(L.WROTE) == ["one"]
    L.WROTE.clear()


def test_a_guard_answers_before_it_explains(tree):
    """Nobody reads the explanation, and the pipe for it is full: the answer is there all the same."""
    tree.did(A, CHANGE)
    tree.run("git add f.txt")
    read, write = os.pipe()
    os.set_blocking(write, False)
    while True:
        try:
            os.write(write, b"x" * 512)
        except BlockingIOError:
            break
    os.set_blocking(write, True)
    guard = subprocess.Popen([sys.executable, "-m", "masons_mark", "guard-staged"], cwd=tree.path, text=True,
                             env={**os.environ, **as_session(B)}, stdout=subprocess.PIPE, stderr=write)
    os.close(write)
    late = threading.Timer(30, guard.kill)
    late.start()
    try:
        assert guard.stdout.readline() == "refuse\n" and guard.poll() is None
    finally:
        os.close(read)
        assert guard.wait(60) == 1
        late.cancel()


def test_what_is_written_while_a_lock_is_held_waits_unless_it_is_flushed(tree):
    tree.name(A, "One")
    out = io.StringIO()
    stream = words.Dressed(out)
    with L.held():
        print(f"a {L.session_label(A)}", file=stream)
        assert out.getvalue() == ""
        stream.flush()
        assert out.getvalue() == "a session aaaaaaaa\n"
        print(f"b {L.session_label(A)}", file=stream)
    print("c", file=stream)
    assert out.getvalue() == 'a session aaaaaaaa\nb Claude Code session aaaaaaaa ("One")\nc\n'


def test_the_time_a_hook_has_left_bounds_the_words(tree, monkeypatch):
    tree.did(A, CHANGE)
    monkeypatch.setattr(cli, "HOOK_SECS", 0)
    monkeypatch.setattr(words, "_ask", None)
    assert row(tree.bash(B, OTHER)) == "f.txt is being changed by session aaaaaaaa."


def test_a_guard_whose_message_cannot_be_written_still_refuses(tree):
    tree.did(A, CHANGE)
    tree.run("git add f.txt")
    for closed in ("2>&-", "2>/dev/full"):
        done = tree.run(f"MASONS_MARK_SESSION={B} {sys.executable} -m masons_mark guard-staged {closed} >../answer")
        assert done == 1 and (tree.path.parent / "answer").read_text() == "refuse\n"


def test_nothing_of_it_is_stored(tree):
    tree.name(A, "Fix the login")
    given = {"command": CHANGE, "description": "Rename the helper"}
    tree.hook(A, "PreToolUse", "Bash", given, "k")
    kept = [f.read_bytes() for f in L.state_root(tree.path).rglob("*") if f.is_file()]
    began = time.time()
    tree.run(CHANGE)
    tree.hook(A, "PostToolUse", "Bash", given, "k")
    tree.note(A, CHANGE, "Rename the helper", began, time.time())
    refused = tree.bash(B, OTHER)
    assert "Fix the login" in refused and "Rename the helper" in refused
    kept += [f.read_bytes() for f in L.state_root(tree.path).rglob("*") if f.is_file()]
    assert len(kept) > 2 and not [k for k in kept if b"Fix the login" in k or b"Rename the helper" in k]


def test_a_name_the_terminal_cannot_show_does_not_stop_a_command(tree):
    tree.name(A, "\u2713 done")
    tree.did(A, CHANGE)
    shown = mm(tree.path, "status", env={**as_session(B), "PYTHONIOENCODING": "ascii"})
    assert shown.returncode == 0 and "\\u2713 done" in shown.stdout


# ── file names in the commands a message gives ───────────────────────────────


def test_a_file_name_that_starts_with_a_dash_can_be_pasted(tree):
    tree.run("echo x > -f; git add -- -f; git commit -qm dash")
    tree.did(A, "echo y >> ./-f")
    refused = tree.bash(B, "echo z >> ./-f")
    assert "masons-mark wait -- -f\n" in refused and "claim --from aaaaaaaa -- -f\n" in refused
    assert L.as_arguments(["a b", "c"]) == "'a b' c"
    assert tree.mm(B, "wait", "--timeout", "1", "--", "-f").returncode == 4
