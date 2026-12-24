"""Turn-taking: one test or more for each finding of the first review of 0.2.0, with real commands."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from masons_mark import ledger as L
from masons_mark import shell
from masons_mark import turns as T
from test_turns import RUN, C, Shared, by, until
from test_turns import tree as _tree

from conftest import A, B, git

tree = _tree   # the fixture, under the name the tests ask for

READS, NAMED, ANYTHING = shell.READS, shell.NAMED, shell.ANYTHING


def quiet(tree: Shared, sid: str, hours: float = 7) -> None:
    """As if the ledger last heard of this session that long ago."""
    then = time.time() - hours * 3600
    os.utime(L.state_root(tree.path) / "live" / L._digest(sid), (then, then))


def damage(tree: Shared) -> None:
    path = T._state_path(tree.path)
    state = json.loads(path.read_text())
    state["turns"] = {"f.txt": 7}
    path.write_text(json.dumps(state))


# ── 1: a refused call still shows that its session is there ──────────────────


@pytest.mark.parametrize("tool", ["Edit", "Bash"])
def test_a_refused_call_keeps_the_lines_its_session_already_has(tree, tool):
    assert tree.edit(A, 3, "A") == ""
    tree.bash(B, by(9, "B", "g.txt"))
    quiet(tree, A)
    refused = tree.edit(A, 5, "A", "g.txt") if tool == "Edit" else tree.bash(A, by(5, "A", "g.txt"))
    assert refused.startswith("DENY")
    git(tree.path, "add", "f.txt")
    done = tree.mm(B, "guard-staged")
    assert done.returncode == 1 and "aaaaaaaa" in done.stderr


# ── 2: a fault in turns never costs a claim ──────────────────────────────────


def test_a_claim_is_recorded_when_the_turn_record_is_damaged(tree):
    assert tree.edit(B, 3, "B") == ""
    tree.bash(A, "echo by A > new.txt")
    damage(tree)
    done = tree.mm(A, "claim", "new.txt")
    assert done.returncode == 0 and "turn-taking skipped" in done.stderr and "1 added" in done.stdout
    git(tree.path, "add", "new.txt")
    assert tree.mm(B, "guard-staged").returncode == 1


def test_a_claim_the_ledger_itself_cannot_make_is_not_tried_twice(tree, monkeypatch):
    tree.bash(A, by(3, "A"))
    calls = []

    def broken(*args):
        calls.append(args)
        raise RuntimeError("no")
    monkeypatch.setattr(L, "claim", broken)
    with pytest.raises(RuntimeError):
        T.claim(tree.path, "f.txt", A)
    assert len(calls) == 1


def test_status_speaks_when_the_turn_record_is_damaged(tree):
    damage(tree)
    done = tree.mm(A, "status")
    assert done.returncode == 0 and "session bbbbbbbb" in done.stdout and "turn-taking skipped" in done.stderr


# ── 3: a name that is read wrongly blames somebody else ──────────────────────


@pytest.mark.parametrize("command, level, names", [
    ('echo x >> "my file.txt"', NAMED, {"my file.txt"}),
    ("echo x >> 'my file.txt'", NAMED, {"my file.txt"}),
    ("echo x >> my\\ file.txt", NAMED, {"my file.txt"}),
    ("echo x >docs/'my file'.txt", NAMED, {"docs/my file.txt"}),
    ("echo x >& f.txt", NAMED, {"f.txt"}),
    ("make 2>&1 >&2", ANYTHING, set()),
    ("ls 2>&1", READS, set()),
    ("ls 2>/dev/null", READS, set()),
    ('x="$(echo "a b" > f.txt)"', ANYTHING, {"f.txt"}),
    ('grep "foo > f.txt" g.txt', READS, set()),
    ("grep 'foo > f.txt' g.txt", READS, set()),
    ("ls  # don't > f.txt", READS, set()),
    ("ls # it's\necho x > f.txt # it's", NAMED, {"f.txt"}),
    ("echo it's > f.txt", ANYTHING, {"f.txt"}),
    ("echo x > f.t?t", ANYTHING, set()),
    ("rm my\\ file.txt", NAMED, {"my file.txt"}),
    ("rm {f,g}.txt", ANYTHING, None),
    ("rm [fg].txt", ANYTHING, None),
    ("cp g.txt f.txt > /dev/null", NAMED, {"f.txt"}),
    ("cp g.txt f.txt 2> /dev/null", NAMED, {"f.txt"}),
    ("cp g.txt f.txt < /dev/null", NAMED, {"f.txt"}),
    ("cp -t docs f.txt g.txt", ANYTHING, None),
    ("mv --target-directory=docs f.txt", ANYTHING, None),
    ("ln -s docs/a.md", NAMED, {"a.md"}),
    ("sed -i s/a/b/ f.txt", NAMED, {"f.txt"}),
    ("sed -i.bak s/a/b/ f.txt", ANYTHING, {"f.txt"}),
    ("perl -pi.bak -e s/a/b/ f.txt", ANYTHING, {"f.txt"}),
    ("perl -pi -e s/a/b/ f.txt", NAMED, {"f.txt"}),
    ('curl -o "my file.txt" http://x', NAMED, {"my file.txt"}),
    ("awk '{print > \"f.txt\"}' g.txt", ANYTHING, None),
    ("awk '$3 > 5' g.txt", READS, set()),
    ("cd docs && rm a.md", NAMED, {"docs/a.md"}),
    ('cd "docs" && rm a.md', NAMED, {"docs/a.md"}),
    ("ls && cd docs && rm a.md", ANYTHING, None),
    ("cd docs && ls; cd .. && rm f.txt", ANYTHING, None),
    ("python3 -c \"open('my file.txt','w').write(open('g.txt').read())\"", ANYTHING, None),
    ("python3 -c \"open(f'{x}.txt','w').write(open('g.txt').read())\"", ANYTHING, None),
])
def test_a_command_names_exactly_the_files_it_writes_or_says_it_cannot_tell(repo, command, level, names):
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs/a.md").touch()
    seen = shell.reach(command, str(repo), str(repo))
    assert seen.level == level and (names is None or seen.names == names)


@pytest.mark.parametrize("command, level, names", [
    ("sed -i s/a/b/ 'app/[slug]/page.tsx'", NAMED, {"app/[slug]/page.tsx"}),
    ("sed -i s/a/b/ app/[slug]/page.tsx", NAMED, {"app/[slug]/page.tsx"}),
    ("rm app/\\[slug\\]/page.tsx", NAMED, {"app/[slug]/page.tsx"}),
    ("rm app/[xyz]/page.tsx", ANYTHING, set()),
    ("rm 'app/[slug]'/*", ANYTHING, set()),
    ("echo x > 'app/[slug]/new.tsx'", NAMED, {"app/[slug]/new.tsx"}),
    ("echo x > app/[slug]/page.tsx", NAMED, {"app/[slug]/page.tsx"}),
    ("cp g.txt 'app/[slug]/'", NAMED, {"app/[slug]/g.txt"}),
    ("cd 'app/[slug]' && rm page.tsx", NAMED, {"app/[slug]/page.tsx"}),
    ("cd app/[slug] && rm page.tsx", NAMED, {"app/[slug]/page.tsx"}),
    ("git -C 'app/[slug]' rm page.tsx", NAMED, {"app/[slug]/page.tsx"}),
    ("git checkout -- 'app/[slug]/page.tsx'", NAMED, {"app/[slug]/page.tsx"}),
    ("bash -c \"rm 'app/[slug]/page.tsx'\"", NAMED, {"app/[slug]/page.tsx"}),
    ("cat > 'app/[slug]/page.tsx' <<'E'\nx\nE", NAMED, {"app/[slug]/page.tsx"}),
    ("cat > app/[slug]/page.tsx <<'E'\nx\nE", NAMED, {"app/[slug]/page.tsx"}),
    ("cat > 'my file.txt' <<'E'\nx\nE", NAMED, {"my file.txt"}),
    ("cat > \"$F\" <<'E'\nx\nE", ANYTHING, set()),
    ("cat > $F <<'E'\nx\nE", ANYTHING, set()),
    ("cat > /usr/x/$F <<'E'\nx\nE", READS, set()),
    ("cat <<'E'\nx\nE", READS, set()),
    ("rm 'a$b.txt'", NAMED, {"a$b.txt"}),
    ('rm "a$b.txt"', ANYTHING, set()),
    ('rm "a*b.txt"', NAMED, {"a*b.txt"}),
])
def test_only_brackets_and_dollars_that_the_shell_reads_hide_a_name(repo, command, level, names):
    (repo / "app/[slug]").mkdir(parents=True)
    (repo / "app/[slug]/page.tsx").touch()
    seen = shell.reach(command, str(repo), str(repo))
    assert (seen.level, seen.names) == (level, names)


@pytest.mark.parametrize("command, rel", [
    ('echo by A >> "my file.txt"', "my file.txt"), ("echo by A >> 'my file.txt'", "my file.txt"),
    ("echo by A >> my\\ file.txt", "my file.txt"), ("cp g.txt h.txt > /dev/null", "h.txt"),
    ("sed -i.bak s/a/b/ g.txt", "g.txt.bak")])
def test_a_running_command_is_not_blamed_for_what_another_one_wrote(tree, command, rel):
    tree.start(B, "make x", "long")
    tree.bash(A, command)
    turn = tree.state()["turns"][rel]
    assert list(turn["shell"]) != [B] and A in {*turn["shell"], *turn["doubt"]}
    assert tree.commit(B, rel).returncode == 5


def test_every_name_of_a_long_command_counts(tree):
    many = [f"n{i:03}.txt" for i in range(230)]
    tree.start(B, "make x", "long")
    command = "touch " + " ".join(many)
    tree.bash(A, command)
    turns = tree.state()["turns"]
    assert {tuple(turns[n]["shell"]) for n in many} == {(A,)}


# ── 4: the same change, made again by somebody else ──────────────────────────


def test_a_change_that_comes_back_while_somebody_else_works_is_nobodys_alone(tree):
    tree.bash(A, by(3, "A"))
    changed = (tree.path / "f.txt").read_text()
    tree.bash(A, "git checkout -- f.txt")
    assert tree.bash(B, "make x", during=lambda: (tree.path / "f.txt").write_text(changed))
    turn = tree.state()["turns"]["f.txt"]
    assert (turn["shell"], turn["doubt"]) == ({}, [A, B])
    assert tree.commit(A, "f.txt").returncode == 5 and tree.commit(B, "f.txt").returncode == 5
    assert tree.mm(B, "claim", "f.txt").returncode == 0 and tree.commit(B, "f.txt").returncode == 0


@pytest.mark.parametrize("command, own", [("git stash pop", True), ("git stash pop && make x", False)])
def test_only_a_plain_stash_pop_by_somebody_else_keeps_the_writer(tree, command, own):
    tree.bash(A, by(3, "A"))
    tree.bash(A, "git stash")
    tree.bash(B, command)
    turn = tree.state()["turns"]["f.txt"]
    assert (list(turn["shell"]), turn["doubt"]) == (([A], []) if own else ([], [A, B]))


def test_a_stash_pop_does_not_hide_what_else_its_session_is_running(tree):
    tree.bash(A, by(3, "A"))
    tree.bash(A, "git stash")
    tree.start(B, "make x", "long")
    tree.bash(B, "git stash pop")
    turn = tree.state()["turns"]["f.txt"]
    assert (turn["shell"], turn["doubt"]) == ({}, [A, B])


def test_a_change_its_own_session_brings_back_is_still_its_own(tree):
    tree.bash(A, by(3, "A"))
    tree.bash(A, "git stash")
    tree.bash(A, "git stash pop")
    turn = tree.state()["turns"]["f.txt"]
    assert (list(turn["shell"]), turn["doubt"]) == ([A], [])


# ── 5: what a background command wrote just before it ended ──────────────────


def test_an_edit_call_does_not_retire_a_background_command_before_its_file_was_looked_at(tree):
    command = f"sleep 1.{RUN}; echo late line by A >> f.txt"
    tree.start(A, command)
    job = subprocess.Popen(["bash", "-c", command + "; true"], cwd=tree.path)
    tree.end(A, command)
    given = {"file_path": str(tree.path / "g.txt")}
    tree.hook(B, "PreToolUse", "Edit", given, "e")
    (tree.path / "g.txt").write_text("edited\n")
    job.wait()
    tree.hook(B, "PostToolUse", "Edit", given, "e")
    tree.bash(B, "ls")
    assert list(tree.state()["turns"]["f.txt"]["shell"]) == [A]
    assert tree.commit(B, "f.txt").returncode == 5
    assert not tree.state()["calls"]


def test_another_process_with_the_same_number_is_not_the_one_that_was_seen():
    procs = T.Processes()
    began = procs.start(os.getpid())
    assert procs.alive([os.getpid(), began])
    assert not procs.alive([os.getpid(), began - 60])


# ── 7: waiting ends when it said it would ────────────────────────────────────


def test_a_wait_ends_in_time_while_the_record_is_busy(tree):
    tree.bash(A, by(3, "A"))
    with open(T._state_path(tree.path).with_suffix(".lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        began = time.monotonic()
        code, text = T.wait(tree.path, ["f.txt"], B, limit=1, step=0.1)
        assert time.monotonic() - began < 5
    assert code == 4 and "busy" in text


def test_the_first_in_line_goes_first_even_when_it_looks_later(tree):
    tree.bash(A, by(3, "A"))
    first = tree.waiting(B, "f.txt")
    try:
        assert until(lambda: tree.state()["waits"])
        first.send_signal(signal.SIGSTOP)
        assert tree.commit(A, "f.txt").returncode == 0
        code, text = T.wait(tree.path, ["f.txt"], C, limit=1, step=0.1)
        assert code == 4 and "bbbbbbbb" in text
        first.send_signal(signal.SIGCONT)
        assert "Your turn" in first.communicate(timeout=30)[0]
    finally:
        first.kill()
        first.wait()


def test_a_look_that_changes_nothing_does_not_touch_the_record(tree):
    path = T._state_path(tree.path)
    before = path.stat().st_ino, path.stat().st_mtime_ns
    with T._locked(tree.path):
        pass
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == before


# ── 8: one look reads a bounded amount ───────────────────────────────────────


def test_files_that_were_read_before_count_against_the_same_limit(tree, monkeypatch):
    names = [f"n{i}.txt" for i in range(9)]
    tree.bash(A, "touch " + " ".join(names))
    monkeypatch.setattr(L, "DIRTY_SCAN_CAP", 3)
    read = []
    real = T._content
    monkeypatch.setattr(T, "_content", lambda full: read.append(full.name) or real(full))
    tree.bash(A, "for f in n*.txt; do echo more >> $f; done")
    assert len(read) == 3
    assert all(list(t["shell"]) == [A] for t in tree.state()["turns"].values())


def test_only_so_many_bytes_are_read(tree, monkeypatch):
    monkeypatch.setattr(T, "SCAN_BYTES", 1000)
    tree.bash(A, "for i in 1 2 3 4; do head -c 600 /dev/zero > z$i; done")
    turns = tree.state()["turns"]
    assert sum(t["print"].startswith("stat:") for t in turns.values()) == 3
    assert all(list(t["shell"]) == [A] for t in turns.values())


def test_a_commit_of_many_files_reads_none_of_them_again(tree, monkeypatch):
    names = [f"n{i}.txt" for i in range(9)]
    tree.bash(A, "touch " + " ".join(names))
    git(tree.path, "add", *names)
    git(tree.path, "commit", "-qm", "x", "--no-verify")
    monkeypatch.setattr(T, "_content", lambda full: pytest.fail(f"read {full}"))
    tree.bash(A, "ls")
    assert not tree.state()["turns"] and not tree.state()["aside"]


def test_a_transcript_is_read_in_bounded_steps(tree, monkeypatch):
    monkeypatch.setattr(T, "TRANSCRIPT_BYTES", 300)
    log = tree.log(A)
    log.write_text("")
    call = {"id": "toolu_1", "log": str(log), "from": 0}
    log.write_text("".join(json.dumps({"n": n, "pad": "x" * 80}) + "\n" for n in range(9))
                   + '{"type":"tool_result","id":"toolu_1"}\n{"half": ')
    looks = 1
    while not T._answered(call):
        looks += 1
        assert looks < 9
    assert looks > 2 and call["from"] <= log.stat().st_size


@pytest.mark.parametrize("command", ["cd " + "$'a'" * 40 + "|x", "echo $(" * 3000, "echo x > " + "$'a'" * 40 + "'"])
def test_no_command_takes_long_to_read(command):
    code = "import sys; from masons_mark import shell; print(shell.reach(sys.stdin.read(), '/tmp', '/tmp').level)"
    done = subprocess.run([sys.executable, "-c", code], input=command, capture_output=True, text=True, timeout=10, check=True)
    assert "$(" not in command or done.stdout.strip() == str(ANYTHING)


# ── the ways out that a refusal prints work ──────────────────────────────────


def test_a_short_session_id_can_be_named_in_full(repo):
    shared = Shared(repo)
    shared.bash("alpha", by(3, "A"))
    done = shared.mm(B, "claim", "f.txt")
    assert "claim --from alpha f.txt" in done.stderr
    assert shared.mm(B, "claim", "--from", "alph", "f.txt").returncode != 0
    assert shared.mm(B, "claim", "--from", "alpha", "f.txt").returncode == 0


def test_a_reader_that_quotes_a_redirect_is_not_refused(tree):
    tree.bash(A, by(3, "A"))
    assert tree.start(B, 'grep "x > f.txt" g.txt') == ""
