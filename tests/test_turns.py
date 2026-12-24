"""Turn-taking between open sessions: the real hook, real git and the real commit command.

Every line written carries its true writer's name, so a commit that takes another session's
line is visible."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from masons_mark import ledger as L
from masons_mark import shell
from masons_mark import turns as T
from masons_mark.cli import _agent_hook

from conftest import BASE, MM, A, B, as_session, git, mm

C = "cccccccc-3333-4333-8333-333333333333"
RUN = os.getpid()   # in every command that is left running: `ps` also shows the commands of another test run


class Shared:
    """One working tree and the sessions in it. Only `hook`, `git` and files are used, as in life."""

    def __init__(self, repo: Path):
        self.path, self.count = repo, 0

    def hook(self, sid: str, event: str, tool: str, given: dict, key: str = "", **more) -> str:
        """The hook's answer: a refusal starts with DENY."""
        payload = {"session_id": sid, "cwd": str(self.path), "hook_event_name": event, "tool_name": tool,
                   "tool_input": given, "tool_use_id": key, "transcript_path": str(self.log(sid)), **more}
        said, faults = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(faults):
            assert _agent_hook(payload) == 0      # the command's own entry point, without a new process
        assert not faults.getvalue()
        if not said.getvalue():
            return ""
        out = json.loads(said.getvalue())["hookSpecificOutput"]
        assert out["hookEventName"] == event
        if out.get("permissionDecision") == "deny":
            return "DENY " + out["permissionDecisionReason"]
        return out["additionalContext"]

    def log(self, sid: str) -> Path:
        path = self.path.parent / "transcripts" / f"{sid}.jsonl"
        path.parent.mkdir(exist_ok=True)
        path.touch()
        return path

    def start(self, sid: str, command: str, key: str = "k", **more) -> str:
        return self.hook(sid, "PreToolUse", "Bash", {"command": command}, sid + key, **more)

    def end(self, sid: str, command: str, key: str = "k", failed: bool = False, **more) -> str:
        return self.hook(sid, "PostToolUseFailure" if failed else "PostToolUse", "Bash", {"command": command},
                         sid + key, **more)

    def run(self, command: str) -> int:
        return subprocess.run(["bash", "-c", command], check=False, cwd=self.path, capture_output=True).returncode

    def bash(self, sid: str, command: str, during=None) -> str:
        """One whole shell call: its refusal (DENY ...), or the note after it."""
        self.count += 1
        if refused := self.start(sid, command, str(self.count)):
            return refused
        code = self.run(command)
        if during:
            during()
        return self.end(sid, command, str(self.count), failed=code != 0)

    def edit(self, sid: str, n: int, who: str, rel: str = "f.txt") -> str:
        self.count += 1
        path, given = self.path / rel, {"file_path": str(self.path / rel)}
        if refused := self.hook(sid, "PreToolUse", "Edit", given, str(self.count)):
            return refused
        path.write_text(path.read_text().replace(f"line {n}\n", f"line {n} by {who}\n"))
        self.hook(sid, "PostToolUse", "Edit", given, str(self.count))
        return ""

    def close(self, sid: str) -> None:
        self.hook(sid, "SessionEnd", "", {})

    def commit(self, sid: str, *paths: str, claim: tuple[str, ...] = (), **env: str) -> subprocess.CompletedProcess:
        done = mm(self.path, "commit", "-m", "x", *(x for p in claim for x in ("--claim", p)), "--", *paths,
                  env={**as_session(sid), **env})
        if done.returncode == 0:
            self.mm(sid, "settle")      # what the post-commit hook runs
        return done

    def mm(self, sid: str, *args: str) -> subprocess.CompletedProcess:
        return mm(self.path, *args, env=as_session(sid))

    def waiting(self, sid: str, *args: str) -> subprocess.Popen:
        return subprocess.Popen([*MM, "wait", *args], cwd=self.path, env={**os.environ, **as_session(sid)},
                                stdout=subprocess.PIPE, text=True)

    def committed(self, rel: str = "f.txt") -> str:
        return git(self.path, "show", f"HEAD:{rel}").stdout

    def state(self) -> dict:
        return T._load(T._state_path(self.path))


@pytest.fixture()
def tree(repo):
    (repo / "g.txt").write_text(BASE)
    (repo / "docs").mkdir()
    (repo / "docs/a.md").write_text(BASE)
    (repo / "hidden.py").write_text("from pathlib import Path\nimport sys\np = Path('f' + '.txt')\n"
                                    "p.write_text(p.read_text() + sys.argv[1] + '\\n')\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "files")
    shared = Shared(repo)
    for sid in (A, B):
        shared.bash(sid, "ls")
    return shared


def by(n: int, who: str, rel: str = "f.txt") -> str:
    """A shell command that marks line `n` as written by `who`, on Linux and macOS alike."""
    return f"perl -pi -e 's/^line {n}$/line {n} by {who}/' {rel}"


def hidden(who: str) -> str:
    return f"python3 hidden.py 'more by {who}'"


def until(check, limit: float = 15) -> bool:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.1)
    return False


# ── before a command runs ────────────────────────────────────────────────────


def test_the_second_session_waits_and_the_commit_frees_the_file(tree):
    assert tree.bash(A, by(3, "A")) == ""
    refused = tree.bash(B, by(9, "B"))
    assert refused.startswith("DENY") and "session aaaaaaaa" in refused and "masons-mark wait f.txt" in refused
    assert "by B" not in (tree.path / "f.txt").read_text()
    assert tree.bash(B, by(9, "B", "g.txt")) == ""
    assert tree.commit(A, "f.txt").returncode == 0
    assert tree.bash(B, by(9, "B")) == ""
    done = tree.commit(B, "f.txt", "g.txt")
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("command", [
    "cat >> f.txt <<'E'\nmore by B\nE", "python3 - <<'E'\np='f.txt'\nopen(p,'a').write('more by B')\nE", "cp g.txt f.txt",
    "cd {repo} && sed -i 's|a;b|c|' {repo}/f.txt", "git checkout -- f.txt", "git stash", "git reset --hard", "rm f.txt",
    "echo x | tee -a f.txt", "mv f.txt docs", "cd docs && echo x > ../f.txt", "ruff format f.txt", "rm -rf ../repo/f.txt"])
def test_every_visible_way_to_write_a_held_file_is_refused(tree, command):
    tree.bash(A, by(3, "A"))
    assert "session aaaaaaaa" in tree.bash(B, command.format(repo=tree.path))


@pytest.mark.parametrize("command", [
    "git diff f.txt", "cp f.txt {out}/never", "grep -n line f.txt", "sed -n 1,3p f.txt",
    "python3 -c \"print(open('f.txt').read()[:3])\"", "cat > {out}/x.txt <<'E'\nsed -i s/a/b/ f.txt > f.txt\nE",
    "git log -3 -- f.txt", "git stash list", "cp g.txt docs", "python3 hidden.py x"])
def test_a_command_that_does_not_name_the_file_for_writing_is_not_refused(tree, command):
    tree.bash(A, by(3, "A"))
    assert tree.start(B, command.format(out=tree.path.parent)) == ""


def test_copying_into_a_folder_does_not_wait_for_another_file_in_it(tree):
    tree.bash(A, by(3, "A", "docs/a.md"))
    assert tree.bash(B, "cp g.txt docs") == ""
    assert tree.bash(B, "cp g.txt docs/a.md").startswith("DENY")
    assert tree.bash(B, "rm -rf docs").startswith("DENY")


def test_an_edit_tool_waits_too_and_the_refused_edit_is_not_recorded_as_open(tree):
    tree.bash(A, by(3, "A"))
    assert tree.edit(B, 9, "B").startswith("DENY")
    assert not L._record(tree.path, "f.txt").get("pending")


def test_two_sessions_with_the_edit_tool_share_a_file_and_the_shell_is_refused(tree):
    assert tree.edit(A, 3, "A") == "" and tree.edit(B, 15, "B") == ""
    assert "Use the edit tool on it too" in tree.bash(B, by(9, "B"))
    assert tree.commit(A, "f.txt").returncode == 0
    assert "by A" in tree.committed() and "by B" not in tree.committed()
    assert tree.bash(B, by(9, "B")) == ""          # A's lines are committed, so nothing of A's is left in it
    assert tree.commit(B, "f.txt").returncode == 0
    assert "line 15 by B" in tree.committed() and "line 9 by B" in tree.committed()


def test_new_deleted_and_renamed_files_have_turns(tree):
    tree.bash(A, "echo by A > new.txt; git mv g.txt moved.txt; rm hidden.py")
    for name in ("new.txt", "moved.txt", "g.txt", "hidden.py"):
        assert tree.bash(B, f"echo by B >> {name}").startswith("DENY"), name
    assert tree.commit(B, "hidden.py").returncode == 5


def test_a_file_changed_while_only_one_session_was_open_has_its_writer(repo):
    tree = Shared(repo)
    tree.bash(A, by(3, "A"))
    assert tree.bash(B, by(9, "B")).startswith("DENY")


def test_an_edit_seen_by_another_sessions_call_while_it_runs_takes_no_turn(tree):
    given = {"file_path": str(tree.path / "f.txt")}
    assert tree.hook(B, "PreToolUse", "Edit", given, "e") == ""
    (tree.path / "f.txt").write_text(BASE.replace("line 3\n", "line 3 by B\n"))
    tree.bash(A, "ls")
    tree.hook(B, "PostToolUse", "Edit", given, "e")
    turn = tree.state()["turns"]["f.txt"]
    assert (turn["shell"], turn["doubt"]) == ({}, [])


def test_a_patch_over_two_files_counts_as_one_edit(tree):
    patch = {"command": "*** Begin Patch\n*** Update File: f.txt\n*** Update File: g.txt\n*** End Patch"}
    assert tree.hook(A, "PreToolUse", "apply_patch", patch, "p") == ""
    tree.run("echo by A | tee -a f.txt >> g.txt")
    tree.hook(A, "PostToolUse", "apply_patch", patch, "p")
    state = tree.state()
    assert {r: (t["shell"], t["doubt"]) for r, t in state["turns"].items()} == dict.fromkeys(("f.txt", "g.txt"), ({}, []))
    assert not state["calls"] and T._editors(tree.path, "g.txt") == {A}


# ── who wrote it ─────────────────────────────────────────────────────────────


def test_a_write_the_text_hides_is_found_and_neither_can_commit_it_until_it_is_settled(tree):
    tree.bash(A, by(3, "A"))
    note = tree.bash(B, hidden("B"))
    assert "f.txt changed while" in note and "masons-mark claim" in note
    for sid in (A, B):
        done = tree.commit(sid, "f.txt")
        assert done.returncode == 5, done.stderr
    assert tree.mm(A, "claim", "f.txt").returncode == 0      # A looked, and vouches for the file
    assert tree.commit(A, "f.txt").returncode == 0


def test_a_failed_command_still_counts(tree):
    tree.bash(A, by(3, "A") + "; false")
    assert tree.bash(B, by(9, "B")).startswith("DENY")


def test_a_command_that_names_the_file_is_its_writer_whatever_else_runs(tree):
    """A build or a server of another session could write anything. It is not asked about every file."""
    tree.start(B, "make x", "long")
    assert tree.bash(A, by(3, "A")) == ""
    assert list(tree.state()["turns"]["f.txt"]["shell"]) == [A]
    assert tree.commit(A, "f.txt").returncode == 0


def test_a_command_on_a_file_that_is_gone_for_a_moment_still_names_it(tree):
    """Another session's `rm` or `git stash` can come between a command's start and its write."""
    tree.bash(A, "rm f.txt")
    assert tree.bash(B, "sed -i s/a/b/ f.txt").startswith("DENY")
    assert tree.commit(A, "f.txt").returncode == 0
    tree.start(B, "make x", "long")
    tree.start(A, by(3, "A"), "edit")
    (tree.path / "f.txt").write_text("back\n")
    tree.end(A, by(3, "A"), "edit")
    assert list(tree.state()["turns"]["f.txt"]["shell"]) == [A]


def test_two_commands_that_could_write_anything_leave_the_question_open(tree):
    tree.start(B, "make x", "long")
    assert "could both have written it" in tree.bash(A, hidden("A"))
    for sid, other in ((A, "bbbbbbbb"), (B, "aaaaaaaa")):
        done = tree.commit(sid, "f.txt")
        assert done.returncode == 5 and other in done.stderr
    refused = tree.bash(A, by(3, "A"))
    assert "not known who made the last change" in refused and "masons-mark wait" not in refused
    assert tree.mm(A, "wait", "f.txt").returncode == 3
    assert tree.commit(A, "f.txt", claim=("f.txt",)).returncode == 0


@pytest.mark.parametrize("command", ["git status", "sed -n 1,3p f.txt", "python3 -m pytest -q", "echo x > g.txt"])
def test_a_command_that_cannot_write_the_file_is_no_suspect(tree, command):
    tree.start(B, command, "long")
    assert tree.bash(A, hidden("A")) == ""
    assert tree.commit(A, "f.txt").returncode == 0


def test_a_search_for_code_that_writes_is_no_writer(tree):
    search = "grep -c \"open('docs', 'w')\" f.txt"
    assert shell.reach(search, str(tree.path), str(tree.path)).level == shell.READS
    tree.start(B, search, "search")
    tree.bash(A, "make x", during=lambda: (tree.path / "docs/a.md").write_text(BASE + "more by A\n"))
    assert list(tree.state()["turns"]["docs/a.md"]["shell"]) == [A]


def test_a_change_no_session_made_refuses_nobody(tree):
    """The released version decides alone about a file whose writer is not known."""
    tree.run("echo from an editor >> f.txt")
    tree.bash(B, "ls")
    done = tree.commit(A, "f.txt")
    assert done.returncode == 0 and "NOTE f.txt holds a change whose writer is not known" in done.stderr


def test_files_that_were_already_changed_when_turns_start_have_no_writer(repo):
    (repo / "f.txt").write_text(BASE + "earlier\n")
    tree = Shared(repo)
    tree.bash(A, "make x")
    tree.bash(B, "make x")
    assert tree.state()["turns"]["f.txt"] == {**tree.state()["turns"]["f.txt"], "shell": {}, "doubt": ["?"]}


def test_a_background_command_is_followed_for_the_file_it_names(tree):
    command = f"sleep 2.{RUN}; echo late line by A >> f.txt"
    tree.start(A, command)
    job = subprocess.Popen(["bash", "-c", command + "; true"], cwd=tree.path)
    tree.end(A, command)
    assert job.poll() is None and [c["sid"] for c in tree.state()["calls"].values()] == [A]
    job.wait()
    tree.bash(B, "make x")
    assert list(tree.state()["turns"]["f.txt"]["shell"]) == [A]
    assert tree.commit(B, "f.txt").returncode == 5
    assert not tree.state()["calls"]


def test_a_detached_child_is_followed(tree):
    command = f"nohup bash -c 'sleep 3.{RUN}; echo by A >> f.txt' >/dev/null 2>&1 & true"
    tree.start(A, command)
    tree.run(command)
    tree.end(A, command)
    assert len(tree.state()["calls"]) == 1
    assert until(lambda: "by A" in (tree.path / "f.txt").read_text())
    tree.bash(B, "ls")
    assert list(tree.state()["turns"]["f.txt"]["shell"]) == [A]


def test_two_sessions_of_one_agent_process_keep_their_commands_apart(tree):
    """The same command, started by both: only the one whose process still runs is followed."""
    command = f"sleep 03.{{0}}{RUN}; ./missing by {{0}}"   # `sleep 3` of anybody else is part of `sleep 3.1`
    for sid in (A, B):
        tree.start(sid, command.format("ab".index(sid[0])))
    job = subprocess.Popen(["bash", "-c", command.format(0)], cwd=tree.path)
    for sid in (A, B):
        tree.end(sid, command.format("ab".index(sid[0])))
    assert [c["sid"] for c in tree.state()["calls"].values()] == [A]
    job.wait()


def test_only_a_process_of_this_call_counts_as_left_running(tree):
    command = f"sleep 30.{RUN}; ./missing"
    job = subprocess.Popen(["bash", "-c", command], cwd=tree.path)
    try:
        assert until(lambda: job.pid in T.Processes().rows)
        procs = T.Processes()
        began = procs.start(job.pid)

        def left(sid: str, since: float) -> list[int]:
            state = {"sessions": {B: {"agent": [job.pid, began], "host": T._host()}}} if sid else {"sessions": {}}
            return [pid for pid, _ in T._left_running(state, sid or A, command, since, procs)]
        assert job.pid in left("", began)
        assert job.pid not in left("", began + 60)     # it already ran when the call began
        assert job.pid in left(B, began)
        assert job.pid not in left(A, began)           # it runs below the agent of B
    finally:
        subprocess.run(["pkill", "-P", str(job.pid)], check=False)
        job.kill()
        job.wait()


def test_a_shell_between_the_agent_and_its_hooks_is_not_the_agent():
    procs, when = T.Processes(), "Thu Dec 24 10:00:00 2026"
    procs.known, procs.rows = True, {os.getpid(): (12, when, "python3 hook"), 12: (11, when, "/bin/bash -l"), 11: (1, when, "agent")}
    state = {"sessions": {}}
    for _ in range(2):
        T._seen(state, A, procs)
    assert state["sessions"][A]["agent"][0] == 11


def test_a_server_left_running_never_stops_the_other_session(tree):
    """A's development server runs all day; B works and commits as if it were not there."""
    server = "python3 -m http.server --bind 127.0.0.1 0"
    tree.start(A, server)
    job = subprocess.Popen(["bash", "-c", server + " ; true"], cwd=tree.path, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.3)
        tree.end(A, server)
        assert len(tree.state()["calls"]) == 1
        for n in range(1, 5):
            assert tree.bash(B, by(n, "B") if n % 2 else hidden("B")) == ""
            assert tree.commit(B, "f.txt").returncode == 0
    finally:
        subprocess.run(["pkill", "-P", str(job.pid)], check=False)
        job.wait()


def test_a_command_another_hook_rewrites_still_ends(tree):
    tree.start(B, "make x <<'E'\nE")
    tree.end(B, "make x < rewritten")
    assert not tree.state()["calls"]


@pytest.mark.parametrize("answered", [True, False])
def test_a_call_that_never_ran_is_over_when_the_transcript_says_so(tree, answered):
    """No hook event follows a call another hook refuses. One that waits for an approval has no result yet."""
    tree.start(B, "make x", "b1")
    if answered:
        with tree.log(B).open("a") as log:
            log.write(json.dumps({"content": [{"type": "tool_result", "tool_use_id": B + "b1"}]}, separators=(",", ":")) + "\n")
    assert ("could both" in tree.bash(A, hidden("A"))) is not answered
    assert (tree.commit(A, "f.txt").returncode == 0) is answered


def test_the_end_of_a_reply_ends_its_calls_but_not_a_subagents(tree):
    tree.start(B, "make x", "1")
    tree.start(B, "make y", "2", agent_id="sub")
    tree.hook(B, "Stop", "", {})
    assert [c["agent"] for c in tree.state()["calls"].values()] == [True]


def test_a_stash_that_another_session_brings_back_has_to_be_claimed(tree):
    tree.bash(A, by(3, "A"))
    tree.bash(A, "git stash")
    assert tree.start(B, by(9, "B")) == ""
    tree.end(B, by(9, "B"))
    tree.bash(B, "git stash pop")
    assert tree.commit(B, "f.txt").returncode == 5
    assert tree.commit(A, "f.txt").returncode == 5
    assert tree.mm(A, "claim", "f.txt").returncode == 0
    assert tree.commit(A, "f.txt").returncode == 0


def test_only_so_many_files_are_read_and_the_rest_still_have_writers(tree, monkeypatch):
    monkeypatch.setattr(L, "DIRTY_SCAN_CAP", 3)
    call = {"session_id": A, "cwd": str(tree.path), "tool_name": "Bash", "tool_use_id": "1",
            "tool_input": {"command": "make x"}}
    T.hook({**call, "hook_event_name": "PreToolUse"})
    for n in range(9):
        (tree.path / f"n{n}.txt").write_text("by A\n")
    T.hook({**call, "hook_event_name": "PostToolUse"})
    turns = tree.state()["turns"]
    assert sum(t["print"].startswith("stat:") for t in turns.values()) == 6
    assert all(list(t["shell"]) == [A] for t in turns.values()) and len(turns) == 9
    assert tree.commit(B, "n8.txt").returncode == 5


# ── commit ───────────────────────────────────────────────────────────────────


def test_a_plain_git_commit_is_refused_too(tree):
    tree.bash(A, by(3, "A"))
    git(tree.path, "add", "f.txt")
    refused = tree.mm(B, "guard-staged")
    assert refused.returncode == 1 and refused.stdout == "refuse\n" and "session aaaaaaaa" in refused.stderr
    assert tree.mm(A, "guard-staged").returncode == 0
    assert tree.mm("", "guard-staged").returncode == 0      # a person at a terminal, a script
    assert mm(tree.path, "guard-staged", env={**as_session(B), "MASONS_MARK_ENFORCE": "0"}).returncode == 0
    assert mm(tree.path, "guard-staged", env={**as_session(B), "MASONS_MARK_ADOPT": "aaaaaa"}).returncode == 0


def test_a_whole_commit_is_refused_never_a_part_left_out(tree):
    tree.bash(A, by(3, "A"))
    tree.bash(B, by(9, "B", "g.txt"))
    head = git(tree.path, "rev-parse", "HEAD").stdout
    done = tree.commit(B, "f.txt", "g.txt")
    assert done.returncode == 5 and "f.txt" in done.stderr and "Nothing was committed" in done.stderr
    assert git(tree.path, "rev-parse", "HEAD").stdout == head


def test_a_commit_without_identity_is_refused_for_an_open_sessions_shell_change(tree):
    tree.bash(A, by(3, "A"))
    done = tree.commit("", "f.txt")
    assert done.returncode == 5 and "MASONS_MARK_SESSION" in done.stderr


def test_a_partial_commit_leaves_the_rest_to_its_writer(tree):
    tree.bash(A, by(3, "A"))
    git(tree.path, "add", "f.txt")
    tree.bash(A, by(15, "A"))
    git(tree.path, "commit", "-q", "-m", "part")
    assert tree.bash(B, by(9, "B")).startswith("DENY")
    assert tree.commit(A, "f.txt").returncode == 0


def test_a_closed_sessions_file_is_free_and_the_commit_says_whose_it_was(tree):
    tree.bash(C, "ls")
    tree.bash(A, by(3, "A"))
    tree.close(A)
    assert tree.bash(B, by(9, "B")) == ""
    done = tree.commit(B, "f.txt")
    assert done.returncode == 0 and "made by session aaaaaaaa, which has ended" in done.stderr


def test_a_session_that_ended_still_commits_its_own_files(tree):
    tree.bash(A, by(3, "A"))
    tree.close(A)
    assert tree.commit(A, "f.txt").returncode == 0


def test_a_claim_cannot_take_an_open_sessions_file_unless_it_is_named(tree):
    tree.bash(A, by(3, "A"))
    done = tree.commit(B, "f.txt", claim=("f.txt",))
    assert done.returncode == 5 and "session aaaaaaaa" in done.stderr
    done = tree.mm(B, "claim", "f.txt")
    assert done.returncode == 1 and "claim --from aaaaaaaa f.txt" in done.stderr
    assert tree.mm(B, "claim", "--from", "aaa", "f.txt").returncode == 1
    assert tree.mm(B, "claim", "--from", "aaaaaaaa", "f.txt").returncode == 0
    assert tree.commit(B, "f.txt").returncode == 0
    assert "by A" in tree.committed()


def test_a_claim_lets_both_use_the_edit_tool_and_keeps_the_lines_apart(tree):
    tree.bash(A, by(3, "A"))
    assert tree.mm(A, "claim", "f.txt").returncode == 0
    assert tree.edit(B, 15, "B") == ""
    assert tree.bash(B, by(9, "B")).startswith("DENY")
    assert tree.commit(B, "f.txt").returncode == 0
    assert "by B" in tree.committed() and "by A" not in tree.committed()
    assert tree.commit(A, "f.txt").returncode == 0


def test_adopting_the_writer_commits_its_change(tree):
    tree.bash(A, by(3, "A"))
    assert tree.commit(B, "f.txt", MASONS_MARK_ADOPT="aaaaaaaa").returncode == 0


# ── waiting ──────────────────────────────────────────────────────────────────


def test_waiting_ends_by_itself_and_the_file_is_kept_for_the_first_in_line(tree):
    tree.bash(C, "ls")
    tree.bash(A, by(3, "A"))
    first = tree.waiting(B, "f.txt")
    assert until(lambda: "session bbbbbbbb waits for f.txt" in tree.mm(A, "status").stdout)
    time.sleep(1)
    second = tree.waiting(C, "f.txt")
    try:
        assert until(lambda: "session cccccccc waits" in tree.mm(A, "status").stdout)
        assert "bbbbbbbb is waiting for f.txt" in tree.bash(A, "ls")
        assert "is waiting" not in tree.bash(A, "ls")       # said once
        assert first.poll() is None
        assert tree.commit(A, "f.txt").returncode == 0
        assert "Your turn" in first.communicate(timeout=30)[0] and first.returncode == 0
        assert "session bbbbbbbb" in tree.bash(C, by(9, "C")) and second.poll() is None
        tree.bash(B, by(9, "B"))
        assert tree.commit(B, "f.txt").returncode == 0
        assert "Your turn" in second.communicate(timeout=30)[0]
    finally:
        first.kill()
        second.kill()


def test_a_claim_wakes_the_one_who_waits(tree):
    tree.bash(A, by(3, "A"))
    waiter = tree.waiting(B, "f.txt")
    try:
        assert until(lambda: "waits" in tree.mm(A, "status").stdout)
        tree.mm(A, "claim", "f.txt")
        assert "edit tool only" in waiter.communicate(timeout=30)[0] and waiter.returncode == 0
    finally:
        waiter.kill()


def test_two_sessions_never_wait_for_each_other(tree):
    tree.bash(A, by(3, "A"))
    tree.bash(B, by(3, "B", "g.txt"))
    first = tree.waiting(A, "g.txt")
    try:
        assert until(lambda: "waits" in tree.mm(B, "status").stdout)
        second = tree.mm(B, "wait", "f.txt")
        assert second.returncode == 3 and "never end" in second.stdout
        tree.commit(B, "g.txt")
        assert "Your turn" in first.communicate(timeout=30)[0]
    finally:
        first.kill()


def test_waiting_gives_up_and_leaves_no_trace(tree):
    tree.bash(A, by(3, "A"))
    done = tree.mm(B, "wait", "--timeout", "1", "f.txt")
    assert done.returncode == 4 and "session aaaaaaaa" in done.stdout
    assert not tree.state()["waits"]


# ── sessions ─────────────────────────────────────────────────────────────────

AGENT = """
import json, subprocess, sys
for line in sys.stdin:
    done = subprocess.run([sys.executable, "-m", "masons_mark", "hook"], input=line, capture_output=True, text=True)
    print(json.dumps([done.returncode, done.stdout, done.stderr]), flush=True)
"""


@contextlib.contextmanager
def agent(tree: Shared):
    """A session whose hooks run below a process of its own, as a real agent's do."""
    proc = subprocess.Popen([sys.executable, "-c", AGENT], cwd=tree.path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def bash(sid: str, command: str) -> None:
        tree.count += 1
        for event in ("PreToolUse", "PostToolUse"):
            payload = {"session_id": sid, "cwd": str(tree.path), "hook_event_name": event, "tool_name": "Bash",
                       "tool_input": {"command": command}, "tool_use_id": str(tree.count)}
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            assert json.loads(proc.stdout.readline()) == [0, "", ""]
            if event == "PreToolUse":
                tree.run(command)
    try:
        yield proc, bash
    finally:
        proc.kill()
        proc.wait()
        proc.stdin.close()
        proc.stdout.close()


def test_a_killed_agent_does_not_hold_its_files(tree):
    with agent(tree) as (proc, bash):
        bash(C, by(3, "C"))
        assert tree.state()["sessions"][C]["agent"][0] == proc.pid
        assert tree.bash(B, by(9, "B")).startswith("DENY")
        proc.kill()
        proc.wait()
        assert tree.bash(B, by(9, "B")) == ""
    with agent(tree) as (proc, bash):          # the same session, resumed in a new process
        bash(C, by(4, "C", "g.txt"))
        assert tree.state()["sessions"][C]["agent"][0] == proc.pid
        assert tree.bash(B, by(9, "B", "g.txt")).startswith("DENY")


def test_without_a_process_table_the_time_of_the_last_call_decides(tree, monkeypatch):
    (tree.path.parent / "bin").mkdir()
    for tool in ("git", "bash", "perl", "ls"):
        (tree.path.parent / "bin" / tool).symlink_to(shutil.which(tool))
    monkeypatch.setenv("PATH", str(tree.path.parent / "bin"))
    assert not T.Processes().known
    tree.bash(A, by(3, "A"))
    assert tree.bash(B, by(9, "B")).startswith("DENY")
    monkeypatch.setenv("MASONS_MARK_LIVE_TTL", "1")
    time.sleep(1.2)
    assert tree.bash(B, by(9, "B")) == ""


def test_a_session_whose_settings_send_no_start_is_never_named_but_leaves_a_doubt(tree):
    """Settings of an earlier version: its commands are seen only when they are over."""
    tree.run(hidden("B"))
    tree.end(B, hidden("B"))
    assert tree.state()["sessions"][B]["unwired"]
    assert tree.commit(B, "f.txt").returncode == 0
    tree.bash(A, hidden("A"))
    assert set(tree.state()["turns"]["f.txt"]["doubt"]) == {A, "?"}
    assert tree.commit(A, "f.txt").returncode == 0
    tree.bash(A, by(3, "A"))
    assert list(tree.state()["turns"]["f.txt"]["shell"]) == [A]
    tree.bash(B, "ls")
    assert not tree.state()["sessions"][B]["unwired"]


# ── off, inactive, broken ────────────────────────────────────────────────────


def test_settings_of_the_earlier_version_change_nothing(repo):
    """Turns start with a shell PreToolUse event. Without one there is no record and no refusal."""
    tree = Shared(repo)
    for sid, n in ((A, 3), (B, 9)):
        tree.run(by(n, "x"))
        assert not tree.end(sid, by(n, "x")).startswith("DENY")
        assert tree.edit(sid, n + 1, "x") == ""
    assert not T.active(repo) and not (L.state_root(repo) / "turns").exists()
    assert tree.mm(A, "wait", "f.txt").returncode == 0
    assert "File turns" not in tree.mm(A, "status").stdout


@pytest.mark.parametrize("switch", [{"MASONS_MARK_TURNS": "0"}, {"MASONS_MARK_OFF": "1"}])
def test_the_off_switch(tree, monkeypatch, switch):
    tree.bash(A, by(3, "A"))
    for name, value in switch.items():
        monkeypatch.setenv(name, value)
    assert tree.start(B, by(9, "B")) == ""
    assert tree.commit(B, "f.txt").returncode == 0


@pytest.mark.parametrize("text", ["{broken", "[]", '{"version": 0}'])
def test_an_unreadable_record_names_nobody(tree, text):
    tree.bash(A, by(3, "A"))
    T._state_path(tree.path).write_text(text)
    assert tree.bash(B, hidden("B")) == ""
    turn = tree.state()["turns"]["f.txt"]
    assert turn["doubt"] == ["?"] and list(turn["shell"]) == [B]      # B's own change is known, the earlier one is not


def test_a_fault_in_turns_leaves_the_released_behaviour(tree):
    tree.bash(A, by(3, "A"))
    state = json.loads(T._state_path(tree.path).read_text())
    state["turns"]["f.txt"] = 7
    T._state_path(tree.path).write_text(json.dumps(state))
    payload = {"session_id": B, "cwd": str(tree.path), "hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": by(9, "B")}}
    done = mm(tree.path, "hook", stdin=json.dumps(payload))
    assert (done.returncode, done.stdout) == (0, "") and "turn-taking skipped" in done.stderr
    done = tree.commit(B, "f.txt")
    assert done.returncode == 0 and "turn-taking skipped" in done.stderr


def test_the_record_holds_no_text_of_a_command_or_a_file(tree):
    tree.start(B, "make x  # sentinel-command")
    tree.bash(A, "echo sentinel-content >> f.txt; TOKEN=sentinel-secret ./missing sentinel-argument")
    tree.start(A, "sed -i s/PASSWORD/sentinel-value/ f.txt; perl -pi -e 's/a/sentinel/' f.txt", "sed")
    assert "f.txt" in T._state_path(tree.path).read_text()
    assert "sentinel" not in T._state_path(tree.path).read_text()


def test_a_repository_behind_a_symlink_is_the_same_repository(tree):
    link = tree.path.parent / "link"
    link.symlink_to(tree.path)
    tree.bash(A, by(3, "A"))
    given = {"command": f"echo x >> {link}/f.txt"}
    assert tree.hook(B, "PreToolUse", "Bash", given, "s1").startswith("DENY")
    assert tree.hook(B, "PreToolUse", "Bash", given, "s2", cwd=str(link)).startswith("DENY")
    assert tree.hook(B, "PreToolUse", "Edit", {"file_path": f"{link}/f.txt"}, "s3", cwd="/").startswith("DENY")


def test_a_link_in_the_repository_is_a_file_of_its_own(tree):
    (tree.path / "alias.txt").symlink_to("f.txt")
    assert shell.reach("rm alias.txt", str(tree.path), str(tree.path)).names == {"alias.txt"}


def test_a_command_that_first_changes_folder_counts_where_it_works(tree):
    tree.bash(A, by(3, "A"))
    given = {"command": f"cd {tree.path} && echo x >> f.txt"}
    assert tree.hook(B, "PreToolUse", "Bash", given, "c1", cwd=str(tree.path.parent)).startswith("DENY")
    out = {"command": f"cd {tree.path.parent} && echo x >> {tree.path}/f.txt"}
    assert tree.hook(B, "PreToolUse", "Bash", out, "c2").startswith("DENY")


def test_a_linked_worktree_has_its_own_turns(tree):
    other = tree.path.parent / "other"
    git(tree.path, "worktree", "add", "-q", str(other), "-b", "side")
    tree.bash(A, by(3, "A"))
    assert tree.hook(B, "PreToolUse", "Bash", {"command": by(3, "B")}, "w", cwd=str(other)) == ""


def test_the_printed_settings_and_the_example_files_agree():
    from masons_mark.install import claude_settings
    folder = Path(__file__).parents[1] / "examples"
    assert json.loads((folder / "claude-code-settings.json").read_text()) == claude_settings()
    codex = json.loads((folder / "codex-hooks.json").read_text())["hooks"]
    for event in ("PreToolUse", "PostToolUse"):
        assert {"apply_patch", "Bash"} <= set(codex[event][0]["matcher"].split("|"))
    assert {"Stop", "SessionEnd"} <= set(codex)


# ── what a command can do ────────────────────────────────────────────────────

LEVELS = {"reads": shell.READS, "named": shell.NAMED, "anything": shell.ANYTHING}


@pytest.mark.parametrize(("command", "level", "names"), [
    ("git log | head -3; uv run python -m pytest -q tests/a.py 2>&1 | tail", "reads", set()),
    ("grep -n 'a > b; rm x' f.py && echo $(git rev-parse HEAD)", "reads", set()),
    ("M=docs/a.md; sed -i -E '4s|a;b|c|' $M", "anything" if sys.platform == "darwin" else "named", {"docs/a.md"}),
    ("sed -i '' 's/a/b/' f.txt", "named", {"f.txt"}),
    ("cd docs && cp a.md b.md", "named", {"docs/b.md"}),
    ("timeout 9 uv run --project x python - <<'E'\nopen('docs/a.md','w').write('x')\nE", "named", {"docs/a.md"}),
    ("python3 - <<'E'\nimport subprocess\nE", "anything", set()),
    ("python3 no_such_script.py", "anything", set()), ("git pull", "anything", set()), ("make all", "anything", set()),
    ("npm test", "anything", set()), ("npx tsc --noEmit", "reads", set()), ("cargo test", "anything", set()),
    ("ruff check src", "reads", set()), ("ruff check --fix src", "anything", {"src"}), ("ruff format --check src", "reads", set()),
    ("echo $(rm -rf build/x)", "named", {"build/x"}), ("x=$(./tool)", "anything", set()),
    ("D=$(grep -m1 -oE '^A(b)=.*' f.py | tail -1); echo $D", "reads", set()), ("x=$(./tool $(ls))", "anything", set()),
    ("sed -n '/`x`/p' f.py; echo 'a $(./tool)'", "reads", set()), ('echo "it\'s `./tool`"', "anything", set()),
    ("cat > {out}/m.txt <<E\n$(./tool)\nE", "anything", set()), ("cat > {out}/m.txt <<'E'\n$(./tool)\nE", "reads", set()),
    ('T="uv run pytest -q"; ($T tests/a.py >{out}/a.txt 2>&1 &\n$T tests/b.py)', "reads", set()),
    ("tar -x -C {out}/x -f a.tar", "reads", set()), ("tar -x -f a.tar", "anything", set()),
    ("bash -c 'echo x > f.txt; cat g.txt'", "named", {"f.txt"}), ('bash -lc "cd docs && rm a.md"', "named", {"docs/a.md"}),
    ("sh -c './tool'", "anything", set()), ("echo x > $NOWHERE", "anything", set()), ("echo x > /elsewhere/$NAME", "reads", set()),
    ("sed -i -e s/a/b/ -e 's|c*|d|' f.txt g.txt", "anything" if sys.platform == "darwin" else "named", {"f.txt", "g.txt"}), ("perl -0pi -e 's/a/b/' f.txt", "named", {"f.txt"}),
    ("sed -i s/a/b/ $F g.txt", "anything", {"g.txt"}), ("sed -ie s/a/b/ f.txt", "anything", {"f.txt"}),
    ("sed -i s/a/b/ not-there.txt", "named", {"not-there.txt"}), ("perl -pi -e s/a/b/ not-there.txt", "named", {"not-there.txt"}),
    ("sed -i s/a/b/", "anything", set()),
    ("curl -so f.txt x", "named", {"f.txt"}), ("curl -s x -o {out}/x | sort -o{out}/y", "reads", set()), ("curl -sO x", "anything", set()),
    ("sort f.txt -o g.txt", "named", {"g.txt"}), ("yq -i .a f.txt", "anything", set()), ("yq .a f.txt | sort -u", "reads", set()),
    ("docker ps; gh run list", "reads", set()), ("docker run -v .:/w x", "anything", set()), ("gh release download v1", "anything", set()),
    ("npx tsc", "anything", set()), ("gzip f.txt", "anything", set()), ("scp h:f.txt .", "anything", set()),
    ("git -C {out} checkout -- f.txt", "reads", set()), ("git -C docs checkout -- a.md", "named", {"docs/a.md"}),
    ("find . -name x -delete", "anything", set()), ("ls | xargs rm", "anything", set()),
    ("masons-mark commit -m x -- f.txt", "reads", set()), ("echo x > .git/info/exclude", "reads", set())])
def test_what_a_command_can_do(tree, command, level, names):
    seen = shell.reach(command.replace("{out}", str(tree.path.parent)), str(tree.path), str(tree.path))
    assert (seen.level, seen.names) == (LEVELS[level], names)


@pytest.mark.parametrize(("body", "level", "names"), [
    ('from pathlib import Path\nE={1: 2}\nPath("f.txt").write_text("x")', "named", {"f.txt"}),
    ("print(open('docs/a.md').read())", "reads", set()),
    ("import sys\nopen(sys.argv[1],'w').write('x')", "anything", set()),
    ("p = 'f' + '.txt'\nopen(p,'w').write('x')", "named", {"f.txt"}),
    ("import hidden", "anything", set()),
    ("exec(open('{out}/lib.py').read())\nsub('docs/a.md', 1)", "anything", {"docs/a.md"})])
def test_a_script_written_and_run_by_one_command_is_read(tree, body, level, names):
    text = "S={out}; cat > $S/e.py <<'E'\n" + body + "\nE\npython3 $S/e.py; uv run pytest -q tests"
    seen = shell.reach(text.replace("{out}", str(tree.path.parent)), str(tree.path), str(tree.path))
    assert seen.level == LEVELS[level] and names <= seen.names


def test_a_script_rewritten_by_the_command_is_not_judged_by_its_old_text(tree):
    old, root = tree.path.parent / "e.py", str(tree.path)
    old.write_text("print(1)\n")
    assert shell.reach(f"python3 {old}", root, root).level == shell.READS
    seen = shell.reach(f"cat > {old} <<'E'\nopen('f.txt','w').write('x')\nE\npython3 {old}", root, root)
    assert (seen.level, seen.names) == (shell.NAMED, {"f.txt"})
    assert shell.reach(f"echo x > {old}; python3 {old}", root, root).level == shell.ANYTHING


def test_a_word_that_is_also_a_folder_does_not_refuse_a_call(tree):
    tree.bash(B, by(2, "B", "docs/a.md"))
    assert tree.bash(A, "python3 - <<'E'\nopen('g.txt','a').write({'docs': 'by A'}['docs'])\nE") == ""
    assert tree.bash(A, "python3 - <<'E'\nopen('docs/a.md','a').write('by A')\nE").startswith("DENY")
