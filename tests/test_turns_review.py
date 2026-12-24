"""Turn-taking: one test or more for each finding of the first review of 0.2.0, with real commands."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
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


def test_a_claim_is_recorded_when_the_turn_record_cannot_be_reached(tree, monkeypatch):
    calls = []
    monkeypatch.setattr(T, "active", lambda repo: (_ for _ in ()).throw(PermissionError("no")))
    monkeypatch.setattr(L, "claim", lambda *a: calls.append(a) or (1, 0))
    assert T.claim(tree.path, "f.txt", B) == ("", (1, 0), False)
    assert len(calls) == 1


def test_a_commit_goes_on_when_the_turn_record_cannot_be_reached(tree):
    assert tree.edit(B, 3, "B") == ""
    folder = T._state_path(tree.path).parent
    folder.chmod(0)
    try:
        done = tree.commit(B, "f.txt")
        assert done.returncode == 0, done.stderr
        assert os.geteuid() == 0 or "turn-taking skipped" in done.stdout + done.stderr
    finally:
        folder.chmod(0o700)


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
    ('x="$(echo "a b" > f.txt)"', NAMED, {"f.txt"}),
    ('grep "foo > f.txt" g.txt', READS, set()),
    ("grep 'foo > f.txt' g.txt", READS, set()),
    ("ls  # don't > f.txt", READS, set()),
    ("ls # it's\necho x > f.txt # it's", NAMED, {"f.txt"}),
    ("echo it's > f.txt", ANYTHING, set()),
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
    ("python3 -c \"open('my file.txt','w').write(open('g.txt').read())\"", NAMED, {"my file.txt"}),
    ("python3 -c \"open(f'{x}.txt','w').write(open('g.txt').read())\"", ANYTHING, None),
])
def test_a_command_names_exactly_the_files_it_writes_or_says_it_cannot_tell(repo, command, level, names):
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs/a.md").touch()
    seen = shell.reach(command, str(repo), str(repo))
    assert seen.level == level and (names is None or seen.names == names)


@pytest.mark.parametrize("command, level, names", [
    # The second review found the first five; running random commands in a real bash found the rest.
    ("echo \"$(printf 'done)' > f.txt)\"", NAMED, {"f.txt"}),
    ("cat <<E\n$(grep 'x > f.txt' g.txt)\nE", READS, set()),
    ('cd "$dir" && echo x > f.txt', ANYTHING, set()),
    ("cd $dir; sed -i s/a/b/ f.txt", ANYTHING, set()),
    ("git stash pop\ncp g.txt f.txt", ANYTHING, {"f.txt"}),
    ("cat <<E\n$(echo ')' > g.txt)\nE", NAMED, {"g.txt"}),
    ("cat <<'E'\n$(echo x > g.txt)\nE", READS, set()),
    ("cat <<-E > f.txt\n\trm g.txt\n\tE", NAMED, {"f.txt"}),
    ("bash <<E\nrm g.txt\nE", ANYTHING, set()),
    ("echo `echo x > f.txt`", NAMED, {"f.txt"}),
    ("rm $'my file.txt'", NAMED, {"my file.txt"}),
    ("rm $'f\\x2etxt'", ANYTHING, set()),
    ("bash -c $'echo x > f.txt'", NAMED, {"f.txt"}),
    ("[[ b > a ]]; rm f.txt", NAMED, {"f.txt"}),
    ("[[ b > a ]] && ls", READS, set()),
    ("(( 3 > 2 )) && echo $((1 + 2)) > f.txt", NAMED, {"f.txt"}),
    ("case x in x) rm f.txt;; *) ls;; esac", NAMED, {"f.txt"}),
    ("for x in 1 2; do rm f.txt; done > g.txt", NAMED, {"f.txt", "g.txt"}),
    ("f() { rm f.txt; }; f", ANYTHING, set()),
    ("ls > >(cat > f.txt)", ANYTHING, set()),
    ("ls 2>f.txt 1>g.txt", NAMED, {"f.txt", "g.txt"}),
    ("cat g.txt >| f.txt", NAMED, {"f.txt"}),
    ("ln -sf ../f.txt docs/l; echo x > docs/l", ANYTHING, None),
    ("ln -sf $x f.txt", ANYTHING, None),
    ("cd docs && ls &\nrm f.txt", ANYTHING, set()),
    ("ls | cd docs; rm f.txt", ANYTHING, set()),
    ("cd docs | ls; rm f.txt", ANYTHING, set()),
    ("F=x | cd docs; rm f.txt", ANYTHING, set()),
    ("F=x || cd docs; rm f.txt", ANYTHING, set()),
    ("cd docs > f.txt; ls", ANYTHING, set()),
    ("(cd docs); rm f.txt", ANYTHING, set()),
    ("F=f.txt; rm $F", NAMED, {"f.txt"}),
    ("F='f.txt g.txt'; rm $F", ANYTHING, set()),   # two files in bash, one in zsh
    ("F=docs/f.txt; rm $F:t", ANYTHING, set()),
    ("F=f.txt; rm $F[1]", ANYTHING, None),
    ("echo x >! f.txt", ANYTHING, set()),
    ("F='f.txt g.txt'; rm \"$F\"", NAMED, {"f.txt g.txt"}),
    ("F='*.txt'; rm $F", ANYTHING, set()),
    ("IFS=.; F=f.txt; rm $F", ANYTHING, set()),
    ("F=f.txt; F=g.txt; rm $F", ANYTHING, set()),
    ("F=f.txt; . ./.env; rm $F", ANYTHING, set()),
    ("F=f.txt & rm $F", ANYTHING, set()),
    ("F=f.txt | ls; rm $F", ANYTHING, set()),
    ("chmod -x f.txt g.txt", ANYTHING, None),
    ("sed --follow-symlinks -i s/a/b/ f.txt", ANYTHING, None),
    ("sed --file=g.txt s/a/b/ f.txt", ANYTHING, None),
    ("F=f.txt && ls &\nrm $F", ANYTHING, set()),
    ("echo " + 35_000 * "x ", ANYTHING, set()),
    ("ls && F=f.txt &\nrm $F", ANYTHING, set()),
    ("(F=f.txt); rm $F", ANYTHING, set()),
    ("ls || F=f.txt; rm $F", ANYTHING, set()),
    ("if ls; then F=f.txt; fi; rm $F", ANYTHING, set()),
    ("sed -n 'w f.txt' g.txt", ANYTHING, set()),
    ("sed 's/a/b/w f.txt' g.txt", ANYTHING, set()),
    ("F=f.txt\npython3 -c open\\(\\'f.txt\\'\\,\\'w\\'\\).write\\(\\'x\\'\\)", NAMED, {"f.txt"}),
    ("find . | xargs rm", ANYTHING, set()),
    ("find . | xargs grep x", READS, set()),
    ("git -C docs rm a.md", NAMED, {"docs/a.md"}),
    ("git -C $x status", READS, set()),
    ("git -C $x reset --hard", ANYTHING, set()),
    ("tar -cf - docs", READS, set()),
    ("tar -cf x.tar docs", ANYTHING, set()),
    ("source .env", READS, set()),
    ("source x.sh", ANYTHING, set()),
    ("docker run x", ANYTHING, set()),
    ("uniq -c - f.txt", ANYTHING, set()),
    ("uniq -c f.txt", READS, set()),
    ("uniq ?.txt", ANYTHING, set()),
    ("install -m 644 g.txt f.txt", NAMED, {"f.txt"}),
    ("install g.txt f.txt -m 644", ANYTHING, set()),
    ("install -d docs f.txt", ANYTHING, set()),
    ('sed -n "$a,${b}p" f.txt', READS, set()),
    ('sed -n "$a" f.txt', ANYTHING, set()),
    ("T='rm f.txt'; $T", NAMED, {"f.txt"}),
    ("T='uv run pytest -q'; $T tests && time $T docs", READS, set()),
    ("T='uv run pytest -q'; timeout 60 $T tests", ANYTHING, set()),
    ("$'rm f.txt'", ANYTHING, set()),
    # An option or a script that is not recognised may do anything.
    ("chmod +x f.txt", NAMED, {"f.txt"}),
    ("chmod -x f.txt", ANYTHING, {"f.txt"}),
    ("chmod --reference=g.txt f.txt", ANYTHING, {"f.txt"}),
    ("""awk '{print $1 ";" > "f.txt"}' g.txt""", ANYTHING, set()),
    ("""awk 'BEGIN {"rm f.txt" | getline}'""", ANYTHING, set()),
    ("awk -F'|' -v n=1 '$2 > n {print $1}' g.txt", READS, set()),
    ("awk -f x.awk g.txt", ANYTHING, set()),
    ("git rm '*.txt'", ANYTHING, None),
    ("git checkout -- ':/f.txt'", ANYTHING, None),
    ("git rm -r --pathspec-from-file=x", ANYTHING, set()),
    ("sed 's%a%b%w f.txt' g.txt", ANYTHING, set()),
    ("sed 's_a_b_w f.txt' g.txt", ANYTHING, set()),
    ("sed -n '1wf.txt' g.txt", ANYTHING, set()),
    ("sed -f x.sed g.txt", ANYTHING, set()),
    ("sed -E -n '/a[/b/,$p;s,x/w y,z,gp;5q' g.txt", ANYTHING, set()),
    ("sed -E -n '/a[bc]/,$p;s,x/w y,z,gp;5q' g.txt", READS, set()),
    ("sed ':a;N;$!ba;s/\\n/ /g' g.txt", READS, set()),
    ("sed -I '' s/a/b/ f.txt", NAMED, {"f.txt"}),
    ("perl -MFile::Copy -e 'copy(q(g.txt), q(f.txt))'", ANYTHING, set()),
    ("perl -pi -e 's%a%unlink q(f.txt)%e' g.txt", ANYTHING, {"g.txt"}),
    ("perl -pi -e 's/a/@{[unlink q(f.txt)]}/' g.txt", ANYTHING, {"g.txt"}),
    ("cp -r docs/ new", NAMED, {"new"}),
    ("cp -r docs/ docs", NAMED, {"docs"}),
    ("ln -sfn f.txt docs", ANYTHING, None),
    ("base64 -i g.txt -o f.txt", ANYTHING, set()),
    ("less -o f.txt g.txt", ANYTHING, set()),
    ("sort --out=f.txt g.txt", ANYTHING, set()),
    ("cargo build", ANYTHING, set()),
    ("cargo test --locked", READS, set()),
    ("go build", ANYTHING, set()),
    ("go test -coverprofile f.txt ./...", ANYTHING, set()),
    ("go test -v -run=X ./...", READS, set()),
    ("pytest --junitxml=f.txt", ANYTHING, set()),
    ("pytest -q -x --tb=short tests", READS, set()),
    ("psql -f x.sql", ANYTHING, set()),
    ("psql <<'E'\n\\o f.txt\nE", ANYTHING, set()),
    ("ruff check --fix-only .", ANYTHING, None),
    ("ruff check .", READS, set()),
    ("python3 -c 'import numpy as np; np.savetxt(\"f.txt\", [1])'", ANYTHING, set()),
    ("echo 'x > f.txt'\\''y'", READS, set()),
    ("echo x >", ANYTHING, set()),
    ("echo x\u00a0> f.txt", ANYTHING, None),
])
def test_a_command_is_divided_as_a_real_shell_divides_it(repo, command, level, names):
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs/a.md").touch()
    seen = shell.reach(command, str(repo), str(repo))
    assert seen.level == level and (names is None or seen.names == names)


@pytest.mark.parametrize("sh", [pytest.param(s, marks=pytest.mark.skipif(not shutil.which(s), reason="not here")) for s in ("bash", "zsh")])
@pytest.mark.parametrize("command", [
    "F='my file.txt'; rm $F", "F='f.txt g.txt'; rm $F", 'F="my file.txt"; rm "$F"', "F=f.txt; rm $F", "F=docs/f.txt; rm $F:t", "echo x >! f.txt",
    "echo x > f.txt > g.txt", "echo \"$(printf 'done)' > f.txt)\"", "cat <<E\n$(echo ')' > g.txt)\nE", "cd docs && ls &\nwait; rm f.txt", "echo x | cd docs; rm f.txt",
    "F=g.txt | cd docs; rm f.txt", "rm $'my file.txt'", "[[ b > a ]] && rm f.txt", "case x in x) rm f.txt;; esac", "chmod -x f.txt", "F='*.txt'; rm $F",
    "echo x >& f.txt", "echo x &> f.txt", "ls # it's > g.txt\nrm f.txt", "sed 's%o%0%w f.txt' g.txt", "cp -r docs/ new", "mkdir new; cp -r docs/ new", "ln -sfn docs l; echo x > l/a.md",
    "git rm -q '*.txt'"])
def test_what_a_real_shell_writes_was_foreseen(repo, sh, command):
    (repo / "docs").mkdir(exist_ok=True)
    for name in ("f.txt", "g.txt", "my file.txt", "docs/f.txt", "docs/a.md"):
        (repo / name).write_text("one\n")
        (repo / name).chmod(0o755)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "files", "--no-verify")
    seen = shell.reach(command, str(repo), str(repo))
    subprocess.run([sh, "-c", command], cwd=repo, capture_output=True, stdin=subprocess.DEVNULL, timeout=20, check=False)
    assert seen.level == ANYTHING or all(any(shell.covers(n, rel) for n in seen.names) for rel in T._dirty(repo))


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
    ("git checkout -- 'app/[slug]/page.tsx'", ANYTHING, {"app/[slug]/page.tsx"}),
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


@pytest.mark.parametrize("command", ["git stash pop", "git stash pop && make x", "git stash pop\ncp g.txt f.txt"])
def test_a_stash_pop_by_somebody_else_never_names_one_writer(tree, command):
    tree.bash(A, by(3, "A"))
    tree.bash(A, "cp f.txt g.txt")
    tree.bash(A, "git stash push -- f.txt")
    tree.bash(B, command)
    turn = tree.state()["turns"]["f.txt"]
    assert (turn["shell"], turn["doubt"]) == ({}, [A, B])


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


def test_a_change_whose_content_was_not_read_keeps_its_writer_through_a_stash(tree, monkeypatch):
    monkeypatch.setattr(L, "DIRTY_SCAN_CAP", 3)
    tree.bash(A, "for i in 1 2 3 4 5; do echo by A > a$i.txt; done; " + by(3, "A"))
    assert tree.state()["turns"]["f.txt"]["print"].startswith("stat:")
    tree.bash(A, "git stash push -- f.txt")
    tree.bash(B, "git stash pop")
    turn = tree.state()["turns"]["f.txt"]
    assert (turn["shell"], turn["doubt"]) == ({}, [A, B])
    assert tree.commit(A, "f.txt").returncode == 5 and tree.commit(B, "f.txt").returncode == 5


def test_a_change_that_comes_back_when_the_look_has_read_enough_keeps_its_writer(tree, monkeypatch):
    tree.bash(A, by(3, "A"))
    tree.bash(A, "git stash")
    monkeypatch.setattr(L, "DIRTY_SCAN_CAP", 0)
    tree.bash(B, "git stash pop")
    turn = tree.state()["turns"]["f.txt"]
    assert turn["print"].startswith("stat:")
    assert (turn["shell"], turn["doubt"]) == ({}, [A, B])


@pytest.mark.parametrize("text, level, names", [
    ("print(open('f.txt').read())", READS, set()),
    ("p = 'f.txt'\ns = open(p, encoding='utf-8').read()\nopen(p, 'w').write(s.replace('a', 'b'))", NAMED, {"f.txt"}),
    ("from pathlib import Path\nr = Path('docs')\nfor f in ('a.md', 'b.md'):\n    p = r / f\n    p.write_text('x')", NAMED, {"docs/a.md", "docs/b.md"}),
    ("import os as o\no.replace('g.txt', 'f.txt')", NAMED, {"g.txt", "f.txt"}),
    ("d = 'docs'\nopen(d + '/a.md', mode='a')", NAMED, {"docs/a.md"}),
    ("import datetime\nprint(datetime.datetime.now().replace(hour=1), [].remove, {}.copy())", READS, set()),
    ("o = open\no('f.txt', 'w')", ANYTHING, set()),
    ("from os import remove as r\nr('f.txt')", ANYTHING, set()),
    ("import os\nr = os.remove\nr('f.txt')", ANYTHING, None),
    ("import pathlib\ngetattr(pathlib.Path('f.txt'), 'unlink')()", ANYTHING, set()),
    ("import pathlib\npathlib.os.remove('f.txt')", ANYTHING, None),
    ("import tempfile\ntempfile.mkstemp(dir='.')", ANYTHING, set()),
    ("import sys\nsys.modules['os'].remove('f.txt')", ANYTHING, None),
    ("def g(p):\n    open(p, 'w')\ng('f.txt')", ANYTHING, None),
    ("import glob\nfor p in glob.glob('*'):\n    open(p, 'a')", ANYTHING, None),
    ("open(*['f.txt', 'w'])", ANYTHING, None),
    ("p = 'f.txt'\ndef g(p):\n    open(p, 'w')\ng('g.txt')", ANYTHING, None),
    ("a0 = ''\n" + "".join(f"a{i + 1} = a{i} + a{i}\n" for i in range(20)) + "open('f.txt' + a20, 'w')", ANYTHING, None),
    ("open('f.txt', **{'mode': 'w'})", ANYTHING, None),
    ("p = 'f.txt'\np += 'x'\nopen(p, 'w')", ANYTHING, None),
    ("from pathlib import Path\nPath('f.txt').copy('g.txt')", ANYTHING, None),
    ("().__class__", ANYTHING, set()),
    ("import zipimport", ANYTHING, set()),
    ("import helper", ANYTHING, set()),
    ("import json", ANYTHING, set()),
    ("this is no python", ANYTHING, set()),
    ("a0 = 'x'\n" + "".join(f"a{i + 1} = a{i} + a{i}\n" for i in range(60)) + "open(a60, 'w')", ANYTHING, None),
])
def test_python_code_counts_only_by_calls_that_are_recognised(repo, text, level, names):
    if text == "import json":
        (repo / "json.py").touch()   # it is this one that runs
    seen = shell.reach("python3 - <<'EOF'\n" + text + "\nEOF", str(repo), str(repo))
    assert seen.level == level and (names is None or seen.names == names)


def test_a_file_too_big_to_read_keeps_its_writer_through_a_stash(tree, monkeypatch):
    monkeypatch.setattr(T, "BIG_FILE", 10)
    tree.bash(A, by(3, "A"))
    assert tree.state()["turns"]["f.txt"]["print"].startswith("big:")
    tree.bash(A, "git stash")
    tree.bash(B, "git stash pop")
    turn = tree.state()["turns"]["f.txt"]
    assert (turn["shell"], turn["doubt"]) == ({}, [A, B])


def test_a_big_file_that_somebody_unseen_brings_back_is_in_doubt(tree, monkeypatch):
    monkeypatch.setattr(T, "BIG_FILE", 10)
    tree.bash(A, by(3, "A"))
    tree.bash(A, "git stash")
    git(tree.path, "stash", "pop")   # no session's command: whether it is the same content was not read
    tree.bash(A, "ls")
    turn = tree.state()["turns"]["f.txt"]
    assert turn["shell"] == {} and A in turn["doubt"]


def test_a_claim_works_where_turns_are_not_in_use(repo):
    (repo / "f.txt").write_text("other\n")
    text, moved, settled = T.claim(repo, "f.txt", A)
    assert text == "" and moved != (0, 0) and not settled and L.claim(repo, "f.txt", A) == (0, 0)


def test_a_wait_does_not_sleep_past_its_limit(tree):
    tree.bash(A, by(3, "A"))
    began = time.monotonic()
    assert T.wait(tree.path, ["f.txt"], B, limit=1, step=30)[0] == 4 and time.monotonic() - began < 6


def test_a_big_change_that_is_committed_leaves_nothing_behind(tree, monkeypatch):
    monkeypatch.setattr(L, "DIRTY_SCAN_CAP", 0)
    tree.bash(A, by(3, "A"))
    assert tree.commit(A, "f.txt").returncode == 0
    tree.bash(A, "ls")
    assert not tree.state()["turns"] and not tree.state()["aside"]
    tree.bash(B, by(9, "B"))
    assert list(tree.state()["turns"]["f.txt"]["shell"]) == [B]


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


@pytest.mark.parametrize("jump", [-3600, 3600])
def test_a_wait_does_not_follow_the_clock_on_the_wall(tree, monkeypatch, jump):
    tree.bash(A, by(3, "A"))
    real, began = time.time, time.monotonic()
    monkeypatch.setattr(T.time, "time", lambda: real() + (jump if time.monotonic() > began + 0.5 else 0))
    code, text = T.wait(tree.path, ["f.txt"], B, limit=2, step=0.1)
    took = time.monotonic() - began
    monkeypatch.undo()
    assert code == 4 and "aaaaaaaa still has f.txt" in text and 1.9 < took < 6


def test_a_short_wait_is_not_stretched_by_the_time_between_two_looks(tree):
    tree.bash(A, by(3, "A"))
    with open(T._state_path(tree.path).with_suffix(".lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        began = time.monotonic()
        code, _ = T.wait(tree.path, ["f.txt"], B, limit=1, step=30)
        assert code == 4 and time.monotonic() - began < 4


def freeze(tree: Shared, process) -> None:
    """Stop a waiting process at a moment when it does not hold the turn record."""
    for _ in range(200):
        process.send_signal(signal.SIGSTOP)
        os.waitpid(process.pid, os.WUNTRACED)
        with open(T._state_path(tree.path).with_suffix(".lock"), "a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                process.send_signal(signal.SIGCONT)
                time.sleep(0.02)
    raise AssertionError("it never let go of the turn record")


def test_the_first_in_line_goes_first_even_when_it_looks_later(tree):
    tree.bash(A, by(3, "A"))
    first = tree.waiting(B, "f.txt")
    try:
        assert until(lambda: tree.state()["waits"])
        freeze(tree, first)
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
    while not T._answered(call, [300]):
        looks += 1
        assert looks < 9
    assert looks > 2 and call["from"] <= log.stat().st_size


@pytest.mark.parametrize("ending", ["\n", ""])
def test_one_huge_line_is_read_in_pieces_and_never_twice(tree, monkeypatch, ending):
    monkeypatch.setattr(T, "TRANSCRIPT_PIECE", 1000)
    log = tree.log(A)
    log.write_text('{"id":"toolu_1","pad":"' + "x" * 20_000 + '","type":"tool_result"}' + ending)
    call, total = {"id": "toolu_1", "log": str(log), "from": 0}, 0
    for _ in range(12):
        budget = [3000]
        answered = T._answered(call, budget)
        assert 0 <= budget[0] <= 3000
        total += 3000 - budget[0]
        if answered:
            break
    assert answered == bool(ending) and total < 45_000
    assert call["from"] > 19_000


def test_a_mark_cut_in_two_by_a_piece_is_still_found(tree, monkeypatch):
    monkeypatch.setattr(T, "TRANSCRIPT_PIECE", 1000)
    log = tree.log(A)
    for at in range(960, 1005, 3):
        log.write_text("x" * at + '"toolu_1","type":"tool_result"' + "\n")
        assert T._answered({"id": "toolu_1", "log": str(log), "from": 0}, [100_000])


def test_all_open_calls_share_what_one_look_reads(tree, monkeypatch):
    monkeypatch.setattr(T, "TRANSCRIPT_BYTES", 5000)
    log = tree.log(A)
    log.write_text("")
    for n in range(6):
        tree.hook(A, "PreToolUse", "Bash", {"command": f"make x{n}"}, f"k{n}", transcript_path=str(log))
    log.write_text(("y" * 99 + "\n") * 1000)
    before = [c["from"] for c in tree.state()["calls"].values()]
    with T._locked(tree.path) as state:
        T._scan(tree.path, state, T.Processes())
    after = [c["from"] for c in tree.state()["calls"].values()]
    assert len(after) == 6 and 0 < sum(after) - sum(before) <= 5000


@pytest.mark.parametrize("command", ["cd " + "$'a'" * 40 + "|x", "echo $(" * 3000, "echo x > " + "$'a'" * 40 + "'",
                                     "echo $(" * 120 + "echo x" + ")" * 120 + ' "' + "a b" * 40_000 + '"'])
def test_no_command_takes_long_to_read(command):
    code = ("import sys; from masons_mark import shell; shell.READ_SECS = 99; "   # its time limit must not hide a slow one
            "print(shell.reach(sys.stdin.read(), '/tmp', '/tmp').level)")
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


# ── the third review ─────────────────────────────────────────────────────────


@pytest.fixture()
def folders(tree):
    """The repository under three more names: a link to it, a link to a folder in it, and a folder that is not it."""
    outer = tree.path.parent
    (outer / "link").symlink_to(tree.path)
    (outer / "docs-link").symlink_to(tree.path / "docs")
    (outer / "elsewhere").mkdir()
    return {"ROOT": str(tree.path), "LINK": str(outer / "link"), "DOCS": str(outer / "docs-link"), "OUT": str(outer / "elsewhere")}


@pytest.mark.parametrize("command, level, names", [
    ("git -C ROOT restore --source=other -- f.txt", NAMED, {"f.txt"}),
    ("git -C ROOT/ rm -q f.txt", NAMED, {"f.txt"}),
    ("git -C LINK restore -- f.txt", NAMED, {"f.txt"}),
    ("git -C DOCS restore -- a.md", NAMED, {"docs/a.md"}),
    ("cd LINK && git restore -- f.txt", NAMED, {"f.txt"}),
    ("git -C ROOT stash pop", ANYTHING, set()),
    ("git -C LINK stash pop", ANYTHING, set()),
    ("git -C OUT restore -- f.txt", READS, set()),
    ("git -C OUT stash pop", READS, set()),
    ("git -C OUT/$X stash pop", READS, set()),
    ("git -C OUT -C ROOT restore -- f.txt", NAMED, {"f.txt"}),
    ("git -C OUT -C DOCS restore -- a.md", NAMED, {"docs/a.md"}),
    ("git -C OUT -C LINK stash pop", ANYTHING, set()),
    ("git -C OUT/$X -C ROOT stash pop", ANYTHING, set()),
    ("git -C ROOT -C OUT stash pop", READS, set()),
    ("git -C ROOT -C docs restore -- a.md", NAMED, {"docs/a.md"}),
    ("git -C DOCS -C .. restore -- f.txt", NAMED, {"f.txt"}),   # `..` after a link is where the link leads
    ("git -C DOCS/.. restore -- f.txt", NAMED, {"f.txt"}),
    ("tar -xf x.tar -C ROOT", ANYTHING, set()),
    ("tar -xf x.tar -C LINK", ANYTHING, set()),
    ("tar -xf x.tar -C ROOT -C OUT", ANYTHING, set()),
    ("tar -xf x.tar -C OUT", READS, set()),
    ("mktemp -p ROOT", ANYTHING, set()),
    ("mktemp -p OUT", READS, set()),
])
def test_the_repository_by_its_full_path_is_the_repository(tree, folders, command, level, names):
    for name, path in folders.items():
        command = command.replace(name, path)
    seen = shell.reach(command, str(tree.path), str(tree.path))
    assert (seen.level, seen.names) == (level, names)


@pytest.mark.parametrize("where", ["ROOT", "LINK"])
@pytest.mark.parametrize("how", ["restore --source=other -- f.txt", "stash pop"])
def test_a_change_git_makes_under_the_full_path_is_not_given_to_a_bystander(tree, folders, where, how):
    git(tree.path, "checkout", "-q", "-b", "other")
    tree.run(by(3, "A"))
    git(tree.path, "stash", "-q") if "stash" in how else git(tree.path, "commit", "-qam", "theirs")
    git(tree.path, "checkout", "-q", "-")
    if "stash" in how:
        tree.path.joinpath("g.txt").touch()
    tree.start(B, "make test", "long")
    tree.bash(A, f"git -C {folders[where]} {how}")
    assert "by A" in (tree.path / "f.txt").read_text()
    assert B not in tree.state()["turns"]["f.txt"]["shell"]
    assert tree.mm(A, "claim", "f.txt").returncode == 0
    git(tree.path, "add", "f.txt")
    assert tree.mm(B, "guard-staged").returncode == 1


def test_a_turn_that_names_the_wrong_session_does_not_cost_the_writer_its_claim(tree, monkeypatch):
    tree.bash(A, "ls")
    tree.start(A, "echo", "a")
    tree.start(B, "make test", "b")
    tree.run(by(3, "A"))
    with T._locked(tree.path) as state:      # as if A's command had been read as one that only reads
        for call in state["calls"].values():
            if call["sid"] == A:
                call["level"] = READS
    tree.end(A, "echo", "a")
    assert list(tree.state()["turns"]["f.txt"]["shell"]) == [B]
    refused = tree.mm(A, "claim", "f.txt")
    assert refused.returncode == 1 and "is recorded" in refused.stderr and "claim --from bbbbbbbb f.txt" in refused.stderr
    assert list(tree.state()["turns"]["f.txt"]["shell"]) == [B]      # the turn stands
    git(tree.path, "add", "f.txt")
    done = tree.mm(B, "guard-staged")                                # and the released guard protects A's line
    assert done.returncode == 1 and "aaaaaaaa" in done.stderr
    assert L.claim(tree.path, "f.txt", A) == (0, 0)


def test_the_ledgers_own_error_is_passed_on_when_the_turn_is_anothers(tree, monkeypatch):
    tree.bash(A, by(3, "A"))
    calls = []

    def broken(*args):
        calls.append(args)
        raise OSError("no")

    monkeypatch.setattr(L, "claim", broken)
    with pytest.raises(OSError, match="no"):
        T.claim(tree.path, "f.txt", B)
    assert len(calls) == 1


NESTED = 'echo "${file:-' + "$segment/" * 10 + '${name}}"'


def test_a_default_with_many_variables_is_read_at_once(tree):
    began = time.process_time()
    assert shell.reach(NESTED, str(tree.path), str(tree.path)).level == ANYTHING
    assert shell.reach(NESTED[:-9] + '}"', str(tree.path), str(tree.path)).level == READS
    assert shell.reach("awk '" + "print " * 9_000 + "' f.txt", str(tree.path), str(tree.path)).level == READS
    assert not shell._AWK_WRITES.search("print " * 60_000)
    assert time.process_time() - began < 1


def test_reading_a_command_stops_in_time(tree, monkeypatch):
    def slow(*_):
        while True:
            try:
                time.sleep(0.01)
            except Exception:  # noqa: BLE001, S110 - nothing on the way may swallow the stop
                pass

    monkeypatch.setattr(shell, "READ_SECS", 0.2)
    monkeypatch.setattr(shell.lexer, "read", slow)
    before = signal.getsignal(signal.SIGALRM)
    began = time.monotonic()
    seen = shell.reach("echo x > f.txt", str(tree.path), str(tree.path))
    assert (seen.level, seen.names, seen.whole_tree) == (ANYTHING, set(), False)
    assert shell.start_dir("cd docs && ls", str(tree.path)) == str(tree.path)
    assert time.monotonic() - began < 2
    assert signal.getsignal(signal.SIGALRM) is before and signal.getitimer(signal.ITIMER_REAL)[0] == 0


def test_a_command_is_read_outside_the_main_thread_too(tree):
    seen = []
    worker = threading.Thread(target=lambda: seen.append(shell.reach("rm f.txt", str(tree.path), str(tree.path))))
    worker.start()
    worker.join()
    assert seen[0].names == {"f.txt"}


@pytest.mark.parametrize("command, level", [
    ("python3 - events <<'E'\nprint(1)\nE", READS), ("python3 -u - x.py <<'E'\nprint(1)\nE", READS),
    ("python3 - events <<'E'\nopen('f.txt', 'w')\nE", NAMED), ("python3 events", ANYTHING),
    ("python3 pipe.py", ANYTHING), ("python3 docs", ANYTHING), ("python3 -", ANYTHING),
])
def test_only_a_plain_file_is_opened_as_a_script(tree, command, level):
    os.mkfifo(tree.path / "events")
    os.mkfifo(tree.path / "pipe.py")
    code = ("import sys; from masons_mark import shell; shell.READ_SECS = 99; "   # waiting for a pipe must not be hidden by it
            "print(shell.reach(sys.argv[1], sys.argv[2], sys.argv[2]).level)")
    done = subprocess.run([sys.executable, "-c", code, command, str(tree.path)], capture_output=True, text=True, timeout=10, check=True)
    assert int(done.stdout) == level


@pytest.mark.parametrize("options, level, names", [
    ("check --no-fix", READS, set()), ("check --show-fixes", READS, set()), ("check --unsafe-fixes", READS, set()),
    ("check --select=E501 -q", READS, set()), ("format --check", READS, set()), ("format --diff", READS, set()),
    ("check --fix", ANYTHING, {"docs"}), ("check --fix-only", ANYTHING, {"docs"}), ("check --add-noqa", ANYTHING, {"docs"}),
    ("format", ANYTHING, {"docs"}), ("check -o r.txt", ANYTHING, set()), ("check --output-file=r.txt", ANYTHING, set()),
    ("check --config=fix=true", ANYTHING, set()),
])
def test_ruff_writes_only_with_the_options_that_write(tree, options, level, names):
    seen = shell.reach(f"ruff {options} docs", str(tree.path), str(tree.path))
    assert (seen.level, seen.names) == (level, names)


def test_a_mistaken_claim_leaves_both_sessions_the_way_out_it_names(tree):
    tree.bash(A, by(3, "A"))
    refused = tree.mm(B, "claim", "f.txt")
    assert refused.returncode == 1 and "MASONS_MARK_ADOPT=bbbbbbbb" in refused.stderr
    assert tree.commit(A, "f.txt").returncode != 0
    assert tree.commit(A, "f.txt", MASONS_MARK_ADOPT="bbbbbbbb").returncode == 0
    assert "by A" in tree.committed()


def test_a_writer_whose_commit_is_refused_is_told_how_to_keep_its_lines(tree):
    """No commit records a claim, `--claim` neither, as in 0.1.2; the refusal says what does."""
    tree.bash(B, by(3, "A"))      # A's change, as far as A knows
    refused = tree.commit(A, "f.txt", claim=("f.txt",))
    assert refused.returncode == 5 and "masons-mark claim <path> records that" in refused.stderr
    tree.mm(A, "claim", "f.txt")
    git(tree.path, "add", "f.txt")
    assert tree.mm(B, "guard-staged").returncode == 1
    assert tree.mm(A, "claim", "--from", "bbbbbbbb", "f.txt").returncode == 0
    assert tree.commit(A, "f.txt").returncode == 0


# ── the fourth review ────────────────────────────────────────────────────────


#: Reads f.txt and prints a line. Nothing here says whether `fileinput` writes, so it may write anything.
PRINTS = """python3 - by <<'E'
import sys, fileinput
for line in fileinput.input('f.txt'):
    if sys.argv[1] in line:
        sys.stdout.write(line)
E"""


@pytest.mark.parametrize("argument", ["by", "''", '"$key"', "'' by", "--by"])   # an empty one is one too
def test_python_with_arguments_names_only_what_it_certainly_writes(tree, argument):
    seen = shell.reach(PRINTS.replace("- by", f"- {argument}"), str(tree.path), str(tree.path))
    assert (seen.level, seen.names) == (ANYTHING, set())
    seen = shell.reach("python3 - x <<'E'\nopen('f.txt', 'w').write('x')\nE", str(tree.path), str(tree.path))
    assert (seen.level, seen.names) == (NAMED, {"f.txt"})
    code = " <<'E'\nimport helper\nopen('f.txt', 'w').write(helper.text())\nE"   # nobody knows what `helper` does
    assert shell.reach("python3 -" + code, str(tree.path), str(tree.path)).names == {"f.txt"}
    assert shell.reach("python3 - x" + code, str(tree.path), str(tree.path)).names == set()


def test_a_reader_with_arguments_is_neither_refused_nor_the_only_writer(tree):
    tree.start(A, PRINTS, "a")
    tree.start(B, "make test", "b")
    tree.run(by(3, "B"))
    tree.end(B, "make test", "b")
    tree.end(A, PRINTS, "a")
    turn = tree.state()["turns"]["f.txt"]
    assert not turn["shell"] and sorted(turn["doubt"]) == [A, B]
    tree.mm(B, "claim", "f.txt")
    assert tree.start(A, PRINTS, "c") == ""


@pytest.mark.parametrize("command, whole", [
    ("git -C .. stash push -- f.txt", False), ("git -C .. stash", False), ("git -C .. reset --hard", False),
    ("git -C ABOVE stash", False), ("git -C docs/../.. stash", False), ("git -C docs -C ../.. stash", False),
    ("git -C . stash", True), ("git -C docs stash", True), ("git -C docs/.. stash", True), ("git -C ROOT stash", True),
    ("git -C .. -C ROOT stash", True), ("git stash", True),
])
def test_the_whole_tree_is_this_repositorys(tree, command, whole):
    tree.bash(B, by(3, "B"))
    command = command.replace("ROOT", str(tree.path)).replace("ABOVE", str(tree.path.parent))
    seen = shell.reach(command, str(tree.path), str(tree.path))
    assert (seen.level, seen.names, seen.whole_tree) == (ANYTHING, set(), whole)
    assert tree.start(A, command).startswith("DENY") == whole


def test_a_claim_that_found_nothing_does_not_say_it_was_recorded(tree):
    tree.bash(A, by(3, "A"))
    first = tree.mm(B, "claim", "f.txt")
    assert first.returncode == 1 and "claim of 2 line(s) is recorded" in first.stderr
    again = tree.mm(B, "claim", "f.txt")
    assert again.returncode == 1 and "changed nothing" in again.stderr and "neither" not in again.stderr
    assert "claim --from aaaaaaaa f.txt" in again.stderr
