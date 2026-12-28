"""`masons-mark preview` against the real commit, in made-up repositories."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time

import pytest

import story as S
from story import A, B, Story

from conftest import MM

CODES = {"ready": 0, "nothing": 3, "refused": 5}


@pytest.fixture(params=["edits only", "shell too"])
def make(request, tmp_path, monkeypatch):
    """A repository with a story in it. With "shell too", turns are active, as for agents that report shell calls."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def build(play=None, *, hooks: bool = True) -> Story:
        s = Story(tmp_path / f"r{len(list(tmp_path.iterdir()))}", hooks=hooks)
        if request.param == "shell too":
            s.shell(A, "true")
            s.shell(B, "true")
        if play:
            play(s)
        return s
    return build


def ask(s: Story, me: str = A, leave_out=(), env=None) -> dict:
    named = [x for rel in leave_out for x in ("--leave-out", rel)]
    out = s.run([*MM, "preview", "--json", *(["--session", me] if me else []), *named], check=False, more=env)
    assert not out.stderr, out.stderr
    answer = json.loads(out.stdout)
    assert out.returncode == CODES.get(answer["state"], 4)
    return answer


def disk(s: Story) -> dict[str, str]:
    """Every file of the repository with its content, .git included, but for the lock file."""
    return {str(p.relative_to(s.repo)): hashlib.sha256(p.read_bytes()).hexdigest() for p in s.repo.rglob("*")
            if p.is_file() and not p.name.endswith(".lock")}


def look(s: Story, me: str = A, **more) -> dict:
    before = disk(s)
    answer = ask(s, me, **more)
    assert disk(s) == before, "the preview changed the repository"
    if answer["state"] == "refused":
        assert answer["reasons"] and answer["engine_text"]
    return answer


def commit(s: Story, me: str, paths: list[str]) -> subprocess.CompletedProcess:
    return s.run([*MM, "commit", "-m", "Next", "--", *paths], session=me, check=False)


def same_as_commit(s: Story, answer: dict, me: str = A) -> None:
    """The real commit of the same files records exactly the previewed tree, or stops too."""
    head = s.git("rev-parse", "HEAD")
    done = commit(s, me, answer["paths"])
    if answer["state"] == "ready":
        assert done.returncode == 0, done.stderr
        assert s.git("rev-parse", "HEAD^{tree}").strip() == answer["tree"]
    else:
        assert done.returncode != 0 and s.git("rev-parse", "HEAD") == head


def kinds(answer: dict, place: str = "in") -> list[str]:
    return [e["author"]["kind"] for f in answer["files"] for e in f["edits"] if e["place"] == place]


def doubts(answer: dict) -> set[str]:
    return {d["what"] for d in answer["doubts"]}


# ── same final text, another history ─────────────────────────────────────────


def test_same_final_diff_other_history(make):
    one, two = make(S.one_author), make(S.two_authors)
    assert one.git("diff") == two.git("diff")           # all that git, or a viewer of diffs, can know
    a, b = look(one), look(two)
    assert (a["verdict"], kinds(a), kinds(a, "out")) == ("recorded", ["this", "this"], [])
    assert (b["verdict"], kinds(b), kinds(b, "out")) == ("recorded", ["this"], ["other"])
    assert a["tree"] != b["tree"]
    same_as_commit(one, a)
    same_as_commit(two, b)


def test_the_other_session_sees_its_own_part(make):
    s = make(S.two_authors)
    b = look(s, B)
    assert kinds(b) == ["this"] and "goodbye, " in b["files"][0]["after"] and "hello, " not in b["files"][0]["after"]
    same_as_commit(s, b, B)


# ── refusals, each beside a valid case ───────────────────────────────────────


def test_neighbouring_lines_stop_it_and_separate_lines_do_not(make):
    s = make(S.adjacent)
    a = look(s)
    assert a["verdict"] == "refused" and a["reasons"] == [{"file": "notes.txt", "why": "adjacent", "sessions": [B]}]
    same_as_commit(s, a)
    s = make()
    s.edit(A, "notes.txt", "one", "one, by Anna")
    s.edit(B, "notes.txt", "three", "three, by Bram")
    a = look(s)
    assert a["verdict"] == "recorded" and kinds(a) == ["this"]
    same_as_commit(s, a)


def test_a_new_file_of_two_sessions_stops_it_and_of_one_does_not(make):
    s = make()
    s.edit(A, "new.txt", "", "anna\n")
    a = look(s)
    assert a["verdict"] == "recorded" and a["files"][0]["before"] == "" and a["files"][0]["after"] == "anna\n"
    s.edit(B, "new.txt", "", "bram\n")
    a = look(s)
    assert a["verdict"] == "refused" and a["reasons"][0]["why"] == "whole_file"
    same_as_commit(s, a)


def test_leaving_the_file_out_makes_the_rest_possible(make):
    s = make(S.adjacent)
    s.edit(A, "greet.py", '"hello " + name', '"hello, " + name')
    assert look(s)["verdict"] == "refused"
    a = look(s, leave_out=["notes.txt"])
    assert a["verdict"] == "recorded" and a["paths"] == ["greet.py"]
    same_as_commit(s, a)


def test_overlapping_edits_are_contested(make):
    s = make()
    s.edit(A, "notes.txt", "three", "three, by Anna")
    s.calls += 1
    given = {"file_path": str(s.repo / "notes.txt")}
    for who in (A, B):
        s._tell("PreToolUse", who, "Edit", given)
    s.by_hand("notes.txt", "one", "one, by one of them")
    s._tell("PostToolUse", A, "Edit", given)
    a = look(s)
    assert a["verdict"] == "refused" and a["reasons"][0]["why"] == "contested"
    same_as_commit(s, a)


# ── shell ────────────────────────────────────────────────────────────────────


def test_shell_work_of_another_session_stays_out(make):
    s = make(S.shell)
    a = look(s)
    assert a["verdict"] == "recorded" and a["paths"] == ["greet.py"] and kinds(a, "out") == ["shell_other"]
    same_as_commit(s, a)
    b = look(s, B)
    assert b["verdict"] == "recorded" and kinds(b) == ["shell_this"]
    same_as_commit(s, b, B)


def test_a_new_file_made_by_a_shell_command(make):
    s = make()
    s.shell(A, "true")
    s.shell(B, "printf 'x\\n' > made.txt; printf '\\0\\1' > made.bin")
    s.edit(A, "greet.py", '"hello " + name', '"hello, " + name')
    a, b = look(s), look(s, B)
    assert a["verdict"] == b["verdict"] == "recorded"
    assert kinds(a) == ["this"] and kinds(a, "out") == ["shell_other"] * 2 and kinds(b) == ["shell_this"] * 2
    same_as_commit(s, b, B)
    same_as_commit(s, look(s))


def test_shell_contention_stops_the_file(make):
    s = make()
    s.shell(A, "true")
    s.edit(A, "notes.txt", "three", "three, by Anna")
    s.calls += 1
    s._tell("PreToolUse", B, "Bash", {"command": "python gen.py"})       # it may write anything
    s.by_hand("notes.txt", "one", "one, by a program")
    s._tell("PostToolUse", B, "Bash", {"command": "python gen.py"})
    a = look(s)
    assert a["verdict"] == "refused" and a["reasons"][0]["why"].startswith("shell"), a
    assert "masons-mark check" not in a["engine_text"]
    same_as_commit(s, a)


def test_after_a_shell_command_an_unreported_change_is_not_ours(make):
    """Found in review: the whole file counted as Anna's, as she was its only shell writer."""
    s = make()
    s.shell(A, "true")
    s.shell(A, "printf 'one, by Anna\\ntwo\\nthree\\n' > notes.txt")
    assert look(s)["verdict"] == "recorded"
    s.by_hand("notes.txt", "three", "three, by nobody known")
    a = look(s)
    assert a["verdict"] == "uncertain" and "unknown" in doubts(a)
    same_as_commit(s, a)


# ── what is staged is not what is in the folder ─────────────────────────────


STAGED = {"a line": ("notes.txt", lambda s: s.by_hand("notes.txt", "three", "three, by nobody known")),
          "a mode": ("notes.txt", lambda s: (s.repo / "notes.txt").chmod(0o755)),
          "a binary": ("blob.bin", lambda s: (s.repo / "blob.bin").write_bytes(b"\0by nobody known"))}


@pytest.mark.parametrize("what", STAGED)
def test_a_staged_change_that_left_the_folder_is_not_the_shells(make, what):
    """Found in review: the commit takes what was staged, and the last shell writer of the file got the credit for it."""
    s = make()
    (s.repo / "blob.bin").write_bytes(b"\0")
    s.git("add", "-A")
    s.git("commit", "-qm", "A binary")
    s.shell(A, "true")
    rel, change = STAGED[what]
    before, mode = (s.repo / rel).read_bytes(), (s.repo / rel).stat().st_mode
    change(s)
    s.git("add", rel)
    (s.repo / rel).write_bytes(before)
    (s.repo / rel).chmod(mode)
    s.shell(A, "printf 'by Anna' >> " + rel)
    a = look(s)
    taken = [e["author"]["kind"] for f in a["files"] for e in f["edits"] if e["place"] == "in"]
    assert taken and not {"this", "shell_this"} & set(taken) and a["verdict"] != "recorded", a
    same_as_commit(s, a)


def test_a_file_that_only_git_let_go_of(make):
    """Found in review: after `git rm --cached` the commit deletes the file, which is still in the folder, and its last shell writer got the credit."""
    s = make()
    s.shell(A, "printf 'by Anna\\n' >> notes.txt")
    s.git("rm", "-q", "--cached", "notes.txt")
    a = look(s)
    assert a["state"] == "ready" and a["verdict"] == "uncertain" and set(kinds(a)) == {"unknown"}, a
    same_as_commit(s, a)
    s.shell(A, "rm greet.py")       # this one is gone, through the shell
    a = look(s)
    assert a["verdict"] == "recorded" and set(kinds(a)) == {"shell_this"}
    same_as_commit(s, a)


def test_the_mode_of_a_file_is_a_change_too(make):
    """An edit tool reports lines. That the file also became a program is somebody else's doing until a shell call shows it."""
    s = make(S.one_author)
    (s.repo / "greet.py").chmod(0o755)
    a = look(s)
    first = a["files"][0]["edits"][0]
    assert a["verdict"] == "uncertain" and first["mode"] == "100755" and first["author"]["kind"] == "unknown", a
    assert "its mode, now 100755: nobody reported it" in s.run([*MM, "preview", "--session", A]).stdout
    same_as_commit(s, a)
    s.shell(A, "true")
    s.edit(A, "notes.txt", "two", "two, by Anna")
    s.shell(A, "chmod +x notes.txt")
    a = look(s)
    assert a["verdict"] == "recorded" and [e.get("mode") for e in a["files"][0]["edits"]] == ["100755", None], a
    same_as_commit(s, a)


def test_a_staged_mode_is_nobodys_whatever_the_content_is(make):
    """Found in review: a new file, and one without lines, took the way around the mode."""
    s = make()
    s.write("new.sh", "")
    s.git("add", "new.sh")
    s.write("data.bin", "a\0b")
    s.git("add", "data.bin")
    s.git("commit", "-qm", "Data")
    s.edit(A, "new.sh", "", "echo by Anna\n")
    s.edit(A, "data.bin", "a\0b", "a\0c")
    s.write("later.sh", "")
    s.edit(A, "later.sh", "", "echo by Anna\n")
    assert all("mode" not in e for f in look(s)["files"] for e in f["edits"])
    for name in ("later.sh", "new.sh", "data.bin"):
        s.git("add", "--chmod=+x", name)
        a = look(s, leave_out=[n for n in ("later.sh", "new.sh", "data.bin") if n != name])
        edits = [f for f in a["files"] if f["path"] == name][0]["edits"]
        assert edits[0]["mode"] == "100755" and edits[0]["author"]["kind"] == "unknown" and a["verdict"] == "uncertain", (name, a)
        assert len(edits) == 2 and "mode" not in edits[1], (name, edits)


def test_a_new_program_from_the_shell(make):
    """The counterpart: the shell call that made the file answers for its mode too. And a changed mode alone is one edit, not two."""
    s = make()
    s.shell(A, "printf 'echo hi\\n' > run.sh; chmod +x run.sh; chmod +x notes.txt")
    a = look(s)
    assert a["verdict"] == "recorded", a
    assert {f["path"]: [e.get("mode") for e in f["edits"]] for f in a["files"]} == {"run.sh": ["100755", None], "notes.txt": ["100755"]}
    same_as_commit(s, a)


def test_a_lost_start_is_not_the_shells_either(make):
    """The line may be somebody else's. That the file is as this session's shell command left it does not settle it."""
    s = make()
    s.shell(A, "true")
    s.by_hand("notes.txt", "three", "three, by nobody known")
    s.calls += 1
    s._tell("PostToolUse", A, "Edit", {"file_path": str(s.repo / "notes.txt")})
    s.shell(A, "printf 'one, by Anna\\ntwo\\nthree, by nobody known\\n' > notes.txt")
    a = look(s)
    lost = [e["author"]["kind"] for f in a["files"] for e in f["edits"] if "three, by nobody known" in e["added"]]
    assert lost == ["unknown"] and a["verdict"] == "uncertain", a
    same_as_commit(s, a)


# ── what nobody reported ─────────────────────────────────────────────────────


def test_an_unreported_line_is_named(make):
    s = make(S.unreported)
    a = look(s)
    assert a["verdict"] == "uncertain" and doubts(a) == {"unknown"} and sorted(kinds(a)) == ["this", "unknown"]
    same_as_commit(s, a)


def test_its_own_silence_is_said(make):
    """After some hours others may take over its lines."""
    s = make(S.one_author)
    s.quiet(A)
    a = look(s)
    assert a["verdict"] == "uncertain" and doubts(a) == {"session_quiet"}
    same_as_commit(s, a)


def test_one_edit_of_two_writers_has_no_single_author(make):
    s = make()
    s.edit(A, "notes.txt", "one", "one, by Anna")
    s.edit(B, "notes.txt", "two", "two, by Bram")
    s.quiet(B)
    a = look(s)
    assert kinds(a) == ["mixed"] and a["files"][0]["edits"][0]["author"]["sessions"] == sorted([A, B])
    assert a["verdict"] == "uncertain" and doubts(a) == {"mixed"}
    same_as_commit(s, a)


def test_an_equal_line_of_two_writers_has_no_certain_author(make):
    s = make()
    s.edit(A, "notes.txt", "one", "one\nthe same")
    s.edit(B, "notes.txt", "three", "the same\nthree")
    s.quiet(B)
    a = look(s)
    assert kinds(a) == ["unclear", "unclear"] and a["verdict"] == "uncertain" and doubts(a) == {"unclear"}
    same_as_commit(s, a)


def test_a_quiet_session_is_named(make):
    s = make(S.two_authors)
    s.quiet(B)
    a = look(s)
    assert a["verdict"] == "uncertain" and doubts(a) == {"quiet"} and len(kinds(a)) == 2
    same_as_commit(s, a)


def test_agent_that_reports_only_the_end_of_edits(make):
    """Mason's Mark credits such an agent with everything new in the file. Only its settings tell."""
    s = make()
    s.by_hand("notes.txt", "three", "three, by nobody known")
    s.by_hand("notes.txt", "one", "one, by Anna")
    s.calls += 1
    s._tell("PostToolUse", A, "Edit", {"file_path": str(s.repo / "notes.txt")})
    entry = [{"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "masons-mark hook"}]}]
    s.write(".claude/settings.json", json.dumps({"hooks": {"PostToolUse": entry}}))
    a = look(s)
    assert a["verdict"] == "uncertain" and "ends_only" in doubts(a)
    s.write(".claude/settings.json", json.dumps({"hooks": {"PostToolUse": entry, "PreToolUse": entry}}))
    assert look(s)["agents"]["Claude Code"] == "ok"


def test_a_lost_start_report_is_noticed_without_settings(make):
    s = make()
    s.by_hand("notes.txt", "three", "three, by nobody known")
    s.by_hand("notes.txt", "one", "one, by Anna")
    s.calls += 1
    s._tell("PostToolUse", A, "Edit", {"file_path": str(s.repo / "notes.txt")})
    a = look(s)
    assert a["verdict"] in ("uncertain", "refused", "nothing") and "this" not in kinds(a), a
    same_as_commit(s, a)


def test_a_lost_start_while_another_edit_is_open(make):
    """Then the lines stay recorded as possibly this session's, which a commit takes as well."""
    s = make(S.one_author)
    given = {"file_path": str(s.repo / "notes.txt")}
    s.calls += 1
    s._tell("PreToolUse", A, "Edit", given)           # fails, so it never ends
    s.by_hand("notes.txt", "one", "one, by nobody known")
    s.calls += 1
    s._tell("PreToolUse", B, "Edit", given)
    s.calls += 1
    s._tell("PostToolUse", A, "Edit", given)
    a = look(s)
    assert "unknown" in doubts(a) and "unknown" in kinds(a)


# ── hooks ────────────────────────────────────────────────────────────────────


def test_missing_broken_and_foreign_hooks(make):
    assert doubts(look(make(S.one_author, hooks=False))) == {"hook_missing"}
    s = make(S.one_author)
    assert look(s)["verdict"] == "recorded"
    hook = s.repo / ".git/hooks/pre-commit"
    hook.chmod(0o644)
    assert doubts(look(s)) == {"hook_broken"}
    hook.write_text("#!/bin/sh\nexit 0\n")
    hook.chmod(0o755)
    assert doubts(look(s)) == {"hook_unverified"}


def test_a_repository_without_records(make, tmp_path):
    s = Story(tmp_path / "plain", hooks=False)
    s.by_hand("notes.txt", "one", "ONE")
    assert look(s)["verdict"] == "no_records" and not (s.repo / ".git/masons-mark").exists()


# ── what makes an answer old ─────────────────────────────────────────────────


def test_the_answer_is_bound_to_what_it_saw(make):
    s = make(S.two_authors)
    first = look(s)["binding"]
    assert look(s)["binding"] == first                      # nothing happened: the same answer
    s.write("unrelated.txt", "x\n")
    assert look(s)["binding"]["folder"] != first["folder"]
    (s.repo / "unrelated.txt").unlink()
    assert look(s)["binding"]["id"] == first["id"]
    s.git("add", "greet.py")
    assert look(s)["binding"]["index"] != first["index"]
    s.git("reset", "-q")
    s.git("commit", "-q", "--allow-empty", "-m", "Elsewhere", session=B)
    assert look(s)["binding"]["head"] != first["head"]
    s.quiet(B)
    assert look(s)["binding"]["ownership"] != first["ownership"]


def test_another_author_alone_makes_an_answer_old(make):
    s = make()
    s.shell(A, "sed -i s/one/ONE/ notes.txt")
    first = look(s)
    s.run([*MM, "claim", "notes.txt"], session=A)
    then = look(s)
    assert first["files"][0]["edits"][0]["author"]["kind"] != then["files"][0]["edits"][0]["author"]["kind"] == "this"
    assert first["tree"] == then["tree"] and first["binding"]["ownership"] != then["binding"]["ownership"]


def test_settings_of_the_caller_count(make):
    """`git -c core.autocrlf=input` for an alias: a commit would follow it, so the preview does."""
    s = make()
    s.edit(A, "notes.txt", "one\n", "one\r\n")
    given = {"GIT_CONFIG_PARAMETERS": "'core.autocrlf=input'"}
    assert look(s)["state"] == "ready" and look(s, env=given)["state"] == "nothing"


def test_what_was_staged_by_hand(make):
    s = make(S.two_authors)
    s.git("add", "greet.py")
    a = look(s)
    same_as_commit(s, a)


# ── odd files ────────────────────────────────────────────────────────────────


def test_odd_files(make):
    s = make()
    s.edit(A, "a file with spaces é.txt", "", "x\n")
    s.edit(A, "last line open.txt", "", "no newline")
    for name, data in {"blob.bin": b"\0\1\2", "latin.txt": b"caf\xe9\n"}.items():
        s.calls += 1
        given = {"file_path": str(s.repo / name)}
        s._tell("PreToolUse", A, "Write", given)
        (s.repo / name).write_bytes(data)
        s._tell("PostToolUse", A, "Write", given)
    a = look(s)
    assert a["verdict"] == "recorded" and len(a["files"]) == 4, a
    assert {f["path"] for f in a["files"] if f["after"] is None} == {"blob.bin", "latin.txt"}
    same_as_commit(s, a)


def test_a_deleted_file(make):
    s = make()
    s.calls += 1
    given = {"file_path": str(s.repo / "notes.txt")}
    s._tell("PreToolUse", A, "Edit", given)
    (s.repo / "notes.txt").unlink()
    s._tell("PostToolUse", A, "Edit", given)
    a = look(s)
    assert a["verdict"] == "recorded" and a["files"][0]["after"] == ""
    same_as_commit(s, a)


def ignored(s: Story, *more: str) -> None:
    """Anna deletes a file that git ignores from then on; the deletion is staged. A commit skips it."""
    s.calls += 1
    given = {"file_path": str(s.repo / "notes.txt")}
    s._tell("PreToolUse", A, "Edit", given)
    (s.repo / "notes.txt").unlink()
    s._tell("PostToolUse", A, "Edit", given)
    s.write(".git/info/exclude", "/notes.txt\n")
    s.git("add", "-u", "--", "notes.txt")


def test_a_path_that_a_commit_skips(make):
    """Found in review: "ready", where the commit said that there is nothing to commit."""
    s = make(ignored)
    a = look(s)
    assert a["verdict"] == "nothing" and "ignores" in a["why"] and "notes.txt" in a["engine_text"]
    s.edit(A, "greet.py", "hello", "hallo")
    a = look(s)
    assert a["verdict"] == "recorded" and a["paths"] == ["greet.py"] and "notes.txt" in a["engine_text"]
    s.run([*MM, "commit", "-m", "x", "--", "greet.py", "notes.txt"], session=A)
    assert s.git("rev-parse", "HEAD^{tree}").strip() == a["tree"]


# ── no answer is better than a wrong one ─────────────────────────────────────


def test_steering_variables_are_ignored(make):
    s = make(S.adjacent)
    for steer in ({"MASONS_MARK_OFF": "1"}, {"MASONS_MARK_ADOPT": B}, {"MASONS_MARK_CLAIM": "notes.txt"}):
        assert ask(s, env=steer)["verdict"] == "refused"
    lost = s.run([*MM, "preview", "--json", "--session", A], check=False, more={"GIT_DIR": "/nowhere"})
    assert lost.returncode == 2 and not lost.stdout


def test_bad_questions(make, tmp_path):
    s = make(S.one_author)
    assert ask(s, "")["verdict"] == "choose"
    a = ask(s, "nobody-here")
    assert a["verdict"] == "choose" and "nobody-here" in a["why"]
    assert "nobody-here" in s.run([*MM, "preview", "--session", "nobody-here"], check=False).stdout
    assert ask(s, "../../etc")["verdict"] == "not_checked"


def test_during_a_merge(make):
    s = make(S.one_author)
    (s.repo / ".git/MERGE_HEAD").write_text(s.git("rev-parse", "HEAD"))
    assert ask(s)["verdict"] == "not_checked"


def test_a_merge_that_begins_while_it_waits(make, monkeypatch):
    from masons_mark import preview
    monkeypatch.delenv("MASONS_MARK_STATE_DIR")
    s, real = make(S.one_author), preview.C._lock

    def slow(repo):
        (s.repo / ".git/MERGE_HEAD").write_text(s.git("rev-parse", "HEAD"))
        return real(repo)
    monkeypatch.setattr(preview.C, "_lock", slow)
    a = preview.answer(s.repo, A, [])
    assert a["state"] == "not_checked" and "merge" in a["why"]


def test_a_session_that_wakes_during_the_look(make, monkeypatch):
    """Found in review: its lines were called those of a quiet session, and free to take."""
    from masons_mark import preview
    monkeypatch.delenv("MASONS_MARK_STATE_DIR")
    s = make(S.adjacent)
    s.quiet(B)
    real, looks = preview._look, []
    assert preview.answer(s.repo, A, [])["state"] == "ready"

    def look_and_wake(*args):
        found = real(*args)
        looks.append(found["state"])
        if len(looks) == 1:
            mark = next(m for m in (s.repo / ".git/masons-mark/live").iterdir() if m.read_text().strip() == B)
            os.utime(mark)
        return found
    monkeypatch.setattr(preview, "_look", look_and_wake)
    assert preview.answer(s.repo, A, [])["state"] == "refused" and looks == ["ready", "refused"]


def test_when_the_turns_cannot_be_read_there_is_no_answer(make, monkeypatch):
    """Found in review. A commit goes on without them, with a warning; it still does."""
    from masons_mark import check, preview
    monkeypatch.delenv("MASONS_MARK_STATE_DIR")
    s = make(S.one_author)

    def broken(*_, **__):
        raise OSError("made up")
    monkeypatch.setattr(check.T, "commit_check", broken)
    a = preview.answer(s.repo, A, [])
    assert a["state"] == a["verdict"] == "not_checked" and not a["tree"] and "made up" in a["engine_text"]


@pytest.mark.parametrize("given", ["entries", "git -c"])
@pytest.mark.parametrize("command", ["preview", "check"])
def test_a_look_runs_no_hook_of_the_repository(make, command, given):
    """Found in review: git runs `post-index-change` also for a temporary index, in the shared folder."""
    s = make(S.one_author)
    hook = s.repo / ".git/hooks/post-index-change"
    hook.write_text("#!/bin/sh\necho x >> ran\n")
    hook.chmod(0o755)
    s.git("add", "greet.py")
    assert (s.repo / "ran").exists()        # it does run
    s.git("reset", "-q")
    (s.repo / "ran").unlink()
    more = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.abbrev", "GIT_CONFIG_VALUE_0": "12"}
    if given == "git -c":       # as an alias gets it from `git -c core.hooksPath=…`, which is stronger than those
        more["GIT_CONFIG_PARAMETERS"] = f"'core.hooksPath={s.repo}/.git/hooks'"
    if command == "preview":
        a = look(s, env=more)
        assert a["verdict"] == "recorded" and set(a["hooks"].values()) == {"ok"}     # and it still sees which hooks there are
    else:
        s.run([*MM, "check", "--run", "test $(git config core.abbrev || echo none) = none", "--", "greet.py"], session=A, more=more)
    assert not (s.repo / "ran").exists()


def test_a_large_edit_in_time(make):
    """Found in review: the time grew with the square of the number of edits."""
    from masons_mark import ledger, preview
    owners = {ledger.line_key(sign, f"{word} {i}"): [A] for i in range(0, 120_000, 2) for sign, word in (("-", "line"), ("+", "new"))}
    hunks = [ledger.Hunk(i + 1, 1, [f"line {i}"], [f"new {i}"], i + 1, 1) for i in range(0, 120_000, 2)]
    start = time.monotonic()
    edits = preview._edits(lambda o: {"kind": "this", "sessions": [o]}, A, owners, {}, hunks[::2], hunks)
    took = time.monotonic() - start
    assert len(edits) == len(hunks) and {e["place"] for e in edits} == {"in", "out"} and {e["author"]["kind"] for e in edits} == {"this"}
    assert took < 8, f"{took:.1f} s for {len(hunks)} edits"


def test_many_equal_edits_in_time(make):
    """The same text in many places: its owners are listed once for each of them."""
    from masons_mark import ledger, preview
    count = 40_000
    hunks = [ledger.Hunk(i, 0, [], ["same"], i + 1, 1) for i in range(0, 2 * count, 2)]
    start = time.monotonic()
    lines = preview._as_seen_by(A, {"lines": {ledger.line_key("+", "same"): [A] * count}})
    edits = preview._edits(lambda o: {"kind": "this", "sessions": [o]}, A, lines, {}, hunks, hunks)
    took = time.monotonic() - start
    assert len(edits) == count and {e["author"]["kind"] for e in edits} == {"this"} and took < 5, f"{took:.1f} s"


def test_a_file_too_long_to_show_is_not_loaded(make, monkeypatch):
    from masons_mark import preview
    s = make(S.one_author)
    monkeypatch.setattr(preview, "MAX_TEXT", 10)
    real, asked = preview.L._git, []
    monkeypatch.setattr(preview.L, "_git", lambda repo, *args, **more: (asked.append(args), real(repo, *args, **more))[1])
    assert preview._text(s.repo, "HEAD", "greet.py") is None and asked and not any("blob" in args for args in asked)


def test_a_large_deleted_file_counts(make, monkeypatch):
    from masons_mark import preview
    monkeypatch.delenv("MASONS_MARK_STATE_DIR")
    s = make(S.one_author)
    (s.repo / "test_greet.py").unlink()
    size = len(S.TEST) + len(S.GREET) + (s.repo / "greet.py").stat().st_size
    monkeypatch.setattr(preview, "MAX_BYTES", size - 1)
    assert "too large" in preview.answer(s.repo, A, [])["why"]
    monkeypatch.setattr(preview, "MAX_BYTES", size)
    assert preview.answer(s.repo, A, [])["state"] == "ready"


def test_a_large_staged_file_counts(make, monkeypatch):
    """Found in review: neither in HEAD nor in the folder, and still read."""
    from masons_mark import preview
    monkeypatch.delenv("MASONS_MARK_STATE_DIR")
    s = make(S.one_author)
    rest = len(S.GREET) + (s.repo / "greet.py").stat().st_size
    s.write("large.txt", "x" * 5000)
    s.git("add", "large.txt")
    (s.repo / "large.txt").unlink()
    monkeypatch.setattr(preview, "MAX_BYTES", rest + 4999)
    assert "too large" in preview.answer(s.repo, A, [])["why"]
    monkeypatch.setattr(preview, "MAX_BYTES", rest + 5000)
    assert preview.answer(s.repo, A, [])["state"] == "ready"
    s.git("commit", "-qm", "Large")       # the same content again, under other names: each is read
    for name in ("one.txt", "two.txt"):
        s.git("update-index", "--add", "--cacheinfo", f"100644,{s.git('rev-parse', 'HEAD:large.txt').strip()},{name}")
    s.git("rm", "-q", "--cached", "large.txt")
    size = rest + 3 * 5000
    monkeypatch.setattr(preview, "MAX_BYTES", size - 1)
    assert "too large" in preview.answer(s.repo, A, [])["why"]
    monkeypatch.setattr(preview, "MAX_BYTES", size)
    assert "too large" not in preview.answer(s.repo, A, [])["why"]


def test_a_linked_worktree(make, tmp_path):
    s = make()
    s.git("worktree", "add", "-q", str(tmp_path / "linked"))
    s.repo = tmp_path / "linked"
    s.edit(A, "notes.txt", "one", "one, by Anna")
    a = ask(s)
    assert a["verdict"] == "recorded" and a["paths"] == ["notes.txt"]
    same_as_commit(s, a)


def test_many_files_in_time(make):
    s = make()
    for n in range(290):
        s.write(f"many/{n}.txt", "x\n" * 50)
    s.edit(A, "notes.txt", "one", "one, by Anna")
    start = time.monotonic()
    a = ask(s)
    took = time.monotonic() - start
    print(f"290 changed files: {took:.1f} s")
    assert a["verdict"] == "recorded" and took < 30
    for n in range(290, 310):
        s.write(f"many/{n}.txt", "x\n")
    assert ask(s)["verdict"] == "not_checked"


# ── for people ───────────────────────────────────────────────────────────────


def test_the_words_say_what_the_json_says(make):
    s = make(S.two_authors)
    out = s.run([*MM, "preview", "--session", A])
    assert "Would be committed:\n  greet.py: line 2, +1 -1: this session\n" in out.stdout
    assert "Would stay in the working tree:\n  greet.py: line 10, +1 -1: session " in out.stdout
    assert out.stdout.endswith("this commit would go through; nothing was committed.\n") and not out.stderr
    s = make(S.adjacent)
    out = s.run([*MM, "preview", "--session", A], check=False)
    assert out.returncode == 5 and "adjacent" in out.stdout and out.stdout.endswith("this commit would be refused.\n")
    s = make()
    s.edit(A, "long.txt", "", "x\n" * 100)
    assert "  long.txt: line 1, +100 -0: this session\n" in s.run([*MM, "preview", "--session", A]).stdout
    s = make(S.unreported)
    assert "Not certain: 1 change(s) that would be committed: nobody reported it." in s.run([*MM, "preview", "--session", A]).stdout


def test_without_a_name_it_is_the_calling_session(make):
    s = make(S.two_authors)
    assert json.loads(s.run([*MM, "preview", "--json"], session=B).stdout)["session"] == B
    out = s.run([*MM, "preview"], check=False)
    assert out.returncode == 4 and "no session was named" in out.stdout


@pytest.mark.parametrize("args", [["--sesion", A], ["--session"], ["--session", ""], ["--leave-out"], ["--leave-out", "/etc/passwd"], ["greet.py"]])
def test_a_wrong_command_line_is_no_answer(make, args):
    s = make(S.one_author)
    out = s.run([*MM, "preview", "--json", *args], check=False)
    assert out.returncode == 2 and not out.stdout and out.stderr


def test_the_short_name_of_a_session_is_enough(make):
    """`masons-mark status` shows the first eight characters."""
    s = make(S.one_author)
    s.edit("0123abcd-aaaa", "notes.txt", "one", "one, by a session with a long name")
    a = ask(s, "0123abcd")
    assert a["verdict"] == "recorded" and a["paths"] == ["notes.txt"] and a["session"] == a["binding"]["session"] == "0123abcd-aaaa"
    assert ask(s, "0123abc")["verdict"] == "choose"
    s.edit("0123abcd-bbbb", "new.txt", "", "x\n")
    a = ask(s, "0123abcd")
    assert a["verdict"] == "not_checked" and "0123abcd-aaaa" in a["why"] and "0123abcd-bbbb" in a["why"]


def test_the_short_name_is_only_for_who_types_it(make):
    """Found in review: a session whose own name begins like that of another saw the work of that one as its own."""
    s = make(S.one_author)
    s.edit("project1-next", "notes.txt", "one", "one, by another session")
    a = json.loads(s.run([*MM, "preview", "--json"], session="project1", check=False).stdout)
    assert a["state"] == "choose" and a["session"] == "project1" and not a["tree"]


def test_the_environment_comes_back(make, monkeypatch):
    from masons_mark import preview
    s = make(S.one_author)
    monkeypatch.setenv("MASONS_MARK_ADOPT", B)
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    monkeypatch.delenv("MASONS_MARK_STATE_DIR")
    before = dict(preview.os.environ)
    assert preview.answer(s.repo, A, [])["state"] == "ready"
    assert dict(preview.os.environ) == before


@pytest.mark.parametrize("what", ["a file", "the records"])
def test_what_changes_during_the_look_is_looked_at_again(make, monkeypatch, what):
    from masons_mark import preview
    monkeypatch.delenv("MASONS_MARK_STATE_DIR")
    s = make(S.one_author)
    real, looks, times = preview._look, [], [1]

    def look_and_change(*args):
        found = real(*args)
        looks.append(1)
        if len(looks) <= times[0]:
            if what == "a file":
                s.write("greet.py", (s.repo / "greet.py").read_text() + "# more\n")
            else:
                record = next((s.repo / ".git/masons-mark/files").glob("*.json"))
                record.write_text(record.read_text() + " " * len(looks))
        return found

    monkeypatch.setattr(preview, "_look", look_and_change)
    a = preview.answer(s.repo, A, [])
    assert a["state"] == "ready" and len(looks) == 2
    assert what != "a file" or "# more\n" in a["files"][0]["after"]
    looks.clear()
    times[0] = 99
    a = preview.answer(s.repo, A, [])
    assert a["state"] == "not_checked" and "kept changing" in a["why"]
