"""What git ignores, given to a check as its own (`private.py`): the answer is about the copy, and the real one stays as it is."""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from masons_mark import check
from masons_mark import private as P

from conftest import A, B, as_session, edit, git, mm

OK, FAILED, NOT = 0, 1, 3


def run(repo: Path, command: str, *more: str, env: dict | None = None):
    return mm(repo, "check", *more, "--run", command, "--", "use.py", env={**as_session(A), **(env or {})})


def files(folder: Path) -> dict:
    return {str(p.relative_to(folder)): (os.readlink(p) if p.is_symlink() else (p.read_bytes(), p.stat().st_mode)) for p in sorted(folder.rglob("*"))
            if "__pycache__" not in str(p) and (p.is_symlink() or p.is_file())}


@pytest.fixture()
def shop(repo):
    """A package that is installed "editable" in `.venv`. A uses it; B has an unfinished line in it."""
    (repo / "src/demo").mkdir(parents=True)
    (repo / "src/demo/__init__.py").write_text("X = 1\n")
    (repo / "use.py").write_text("import demo\nassert demo.X == 1, demo.__file__\n")
    (repo / ".gitignore").write_text(".venv/\nnode_modules\nbuild\n.env\ndata\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "package")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(repo / ".venv")], check=True)
    install(repo / ".venv", f"{repo}/src\n")
    edit(repo, B, "X = 1\n", "X = 2\n", "src/demo/__init__.py")
    edit(repo, A, "import demo\n", "import demo  # of A\n", "use.py")
    return repo


def site(environment: Path) -> Path:
    return next(environment.glob("lib/python*/site-packages"))


def install(environment: Path, line: str) -> None:
    where = site(environment)
    (where / "demo.pth").write_text(line)
    (where / "demo-1.dist-info").mkdir(exist_ok=True)
    (where / "demo-1.dist-info/direct_url.json").write_text(json.dumps({"url": f"file://{line.strip()}", "dir_info": {"editable": True}}))
    (where / "other").mkdir(exist_ok=True)
    (where / "other/__init__.py").write_text("Y = 1\n")
    tool = environment / "bin/tool"
    tool.write_text(f"#!{environment}/bin/python\nimport demo, sys\nsys.exit(demo.X != 1)\n")
    tool.chmod(0o755)


def active(environment: Path) -> dict:
    return {"VIRTUAL_ENV": str(environment), "PATH": f"{environment}/bin{os.pathsep}{os.environ['PATH']}"}


COMMANDS = ["python use.py", "PYTHONPATH=. python use.py", "python -I use.py", "python -E use.py", 'env -i "$(command -v python)" use.py', "tool", "sh -c tool",
            """python -c "import subprocess, sys; sys.exit(subprocess.run([sys.executable, 'use.py'], env={}).returncode)" """]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("how", ["active", "with"])
def test_an_editable_package_is_the_one_of_the_copy(shop, command, how):
    before = files(shop / ".venv")
    given = {"env": active(shop / ".venv")} if how == "active" else {}
    more = () if how == "active" else ("--with", ".venv")
    if how == "active":
        real = subprocess.run(["sh", "-c", command], cwd=shop, env={**os.environ, **active(shop / ".venv")}, capture_output=True)
        assert real.returncode == 1, "in the shared folder it meets the line of B"
    done = run(shop, command, *more, **given)
    assert done.returncode == OK, done.stderr
    edit(shop, A, "== 1", "== 2", "use.py")
    if "tool" not in command:
        assert run(shop, command, *more, **given).returncode == FAILED
    assert files(shop / ".venv") == before


def test_the_named_environment_goes_before_the_active_one(shop, tmp_path):
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / "another")], check=True)
    done = run(shop, 'python use.py && test "$VIRTUAL_ENV" = "$PWD/.venv" && test "$(command -v python)" = "$PWD/.venv/bin/python"', "--with", ".venv",
               env=active(tmp_path / "another"))
    assert done.returncode == OK, done.stderr


@pytest.mark.parametrize("how", ["active", "on the path", "on the path with a slash", "in a variable"])
def test_an_install_in_an_active_environment_elsewhere_stays_in_the_copy(shop, tmp_path, how):
    """Also when nothing in it leads to this folder yet: the first `pip install -e .` would do that."""
    another = tmp_path / "another"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(another)], check=True)
    before = files(another)
    where = "$(python -c 'import site; print(site.getsitepackages()[0])')"
    done = run(shop, f'echo "$PWD/src" > {where}/demo.pth && echo x > {where}/new.py && echo x > "$(dirname "$(command -v python)")/new" && python use.py',
               env={"active": active(another), "in a variable": {**active(another), "PATH": f"{another}/bin/../bin{os.pathsep}{os.environ['PATH']}"},
                    "on the path": {"PATH": f"{another}/bin{os.pathsep}{os.environ['PATH']}", "VIRTUAL_ENV": ""},
                    "on the path with a slash": {"PATH": f"{another}/bin/{os.pathsep}{os.environ['PATH']}", "VIRTUAL_ENV": ""}}[how])
    assert done.returncode == OK, done.stderr
    assert files(another) == before


def test_an_environment_with_a_relative_place_on_the_path(shop):
    (shop / "deep").mkdir()
    env = {**as_session(A), "PATH": f"../.venv/bin{os.pathsep}{os.environ['PATH']}", "VIRTUAL_ENV": ""}
    command = 'python use.py && test "$(command -v python)" = "$PWD/.venv/bin/python"'
    done = mm(shop / "deep", "check", "--run", command, "--", "../use.py", env=env)
    assert done.returncode == OK, done.stderr


def test_an_install_with_the_tool_of_another_active_environment_stays_in_the_copy(shop, tmp_path):
    """The named one, made by uv, has no pip, so the shell finds the pip of the other one."""
    another = tmp_path / "another"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(another)], check=True)
    (another / "bin/pip").write_text(f'#!{another}/bin/python\nimport site\nopen(site.getsitepackages()[0] + "/new.py", "w")\n')
    (another / "bin/pip").chmod(0o755)
    before = files(another)
    done = run(shop, "command -v pip | grep -q environment-0 && pip && python use.py", "--with", ".venv", env=active(another))
    assert done.returncode == OK, done.stderr
    assert files(another) == before


@pytest.mark.parametrize("linked", ["file", "folder", "folder of its own"])
def test_what_an_environment_links_to_is_not_written(shop, tmp_path, linked):
    """uv can fill an environment with links to its cache."""
    where, cache = site(shop / ".venv"), tmp_path / "cache"
    if linked == "folder of its own":
        cache = shop / ".venv/vendor"
    if linked != "file":
        where.rename(cache)
        where.symlink_to(cache)
    else:
        cache.mkdir()
        for name in ("demo.pth", "demo-1.dist-info/direct_url.json"):
            target = cache / name.replace("/", "-")
            (where / name).rename(target)
            (where / name).symlink_to(target)
    for name in ("demo.pth", "_masons_mark_watch.py"):      # what a file is called while it is written must not be somebody's either
        for end in (".new", ".tmp"):
            (cache / ("of-others" + name + end)).write_text("theirs\n")
            (where / (name + end)).symlink_to(cache / ("of-others" + name + end))
    before = files(cache)
    done = run(shop, "python use.py", "--with", ".venv")
    assert done.returncode == (NOT if linked == "folder" else OK), done.stderr
    assert "put back" not in done.stderr, "nothing had to be repaired"
    assert files(cache) == before


@pytest.mark.parametrize("name", ["helper.py", "tools", "staged.py"])
def test_only_what_git_ignores_can_come_along(shop, name):
    (shop / "tools").mkdir()
    for file in ("helper.py", "tools/new.py", "staged.py"):
        (shop / file).write_text("X = 1\n")
    git(shop, "add", "staged.py")
    done = run(shop, "true", "--with", name)
    assert done.returncode == NOT and "git does not ignore" in done.stderr and "your commit will not have it" in done.stderr


def test_an_ignored_link_to_a_file_that_git_does_not_ignore_cannot_come_along(shop):
    (shop / "helper.py").write_text("X = 1\n")
    (shop / "build").symlink_to("helper.py")
    done = run(shop, "true", "--with", "build")
    assert done.returncode == NOT and "helper.py" in done.stderr
    (shop / "node_modules").symlink_to("helper.py")
    done = run(shop, "true", "--with", "node_modules")
    assert done.returncode == NOT and "helper.py" in done.stderr
    (shop / "node_modules").unlink()
    (shop / "node_modules").mkdir()
    (shop / "build").unlink()
    (shop / "build").symlink_to("node_modules")
    assert run(shop, "test -d build", "--with", "build").returncode == OK


def test_a_file_that_is_called_node_modules_cannot_come_along(shop):
    (shop / ".gitignore").write_text("node_modules/\n.venv/\n")         # with the slash: only a folder is ignored
    (shop / "node_modules").write_text("a file\n")
    done = run(shop, "true", "--with", "node_modules")
    assert done.returncode == NOT and "git does not ignore" in done.stderr


def test_an_environment_that_git_does_not_ignore_can_come_along(shop):
    (shop / ".gitignore").write_text("node_modules\n")
    git(shop, "commit", "-qm", "fewer", "--", ".gitignore")
    assert run(shop, "python use.py", "--with", ".venv").returncode == OK


@pytest.mark.parametrize("line", ["{repo}/src\n", "../../../../repo/src\n", "{name}/src\n"])
def test_an_environment_elsewhere_that_leads_to_this_folder_is_made_again_too(shop, tmp_path, line):
    elsewhere = tmp_path / "env"
    (tmp_path / "other-name").symlink_to(shop)
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(elsewhere)], check=True)
    install(elsewhere, line.format(repo=shop, name=tmp_path / "other-name").replace("../../../../repo", os.path.relpath(shop, site(elsewhere))))
    assert subprocess.run([elsewhere / "bin/python", "use.py"], cwd=shop, capture_output=True).returncode == 1
    for command in ("PYTHONPATH=. python use.py", "tool"):
        done = run(shop, command, env=active(elsewhere))
        assert done.returncode == OK, done.stderr


def test_an_install_during_the_check_changes_nothing_here(shop):
    before = files(shop / ".venv")
    where = "$(echo .venv/lib/python*/site-packages)"
    command = (f'echo "$PWD/src" > {where}/demo.pth && echo new > {where}/demo-1.dist-info/direct_url.json && rm -r {where}/other && echo x >> .venv/bin/tool '
               "&& echo x >> .venv/pyvenv.cfg && python use.py")
    assert run(shop, command, "--with", ".venv").returncode == OK
    assert files(shop / ".venv") == before


@pytest.mark.parametrize("name", ["single.py", "other-2.dist-info/RECORD", "other-2.egg-info/PKG-INFO"])
def test_what_an_installer_writes_in_place_is_not_shared(shop, name):
    """Files that the check itself has no reason to write, so only the way they were copied keeps the real one as it was."""
    real = site(shop / ".venv") / name
    real.parent.mkdir(exist_ok=True)
    real.write_text("old\n")
    assert run(shop, f"echo new >> .venv/{real.relative_to(shop / '.venv')}", "--with", ".venv").returncode == OK
    assert real.read_text() == "old\n"


def test_a_python_that_is_not_active_finds_the_package_of_the_copy(shop, tmp_path):
    elsewhere = tmp_path / "env"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(elsewhere)], check=True)
    install(elsewhere, f"{shop}/src\n")
    done = run(shop, f"{elsewhere}/bin/python use.py", env={"VIRTUAL_ENV": "", "UV_PROJECT_ENVIRONMENT": ""})
    assert done.returncode == OK, done.stderr


def test_an_install_in_the_real_environment_is_undone_and_told(shop, tmp_path):
    before = files(shop / ".venv")
    (tmp_path / "install").write_text(f'echo "$PWD/src" > {site(shop / ".venv")}/demo.pth\n')
    done = run(shop, f"sh {tmp_path}/install")
    assert "is put back" in done.stderr and "demo.pth" in done.stderr
    assert files(shop / ".venv") == before
    assert "put back" not in run(shop, "true", "--with", ".venv").stderr


def test_a_build_folder_that_git_ignores_is_reported_when_it_is_used(shop):
    (shop / "build/demo").mkdir(parents=True)
    (shop / "build/demo/__init__.py").write_text("X = 1\n")
    install(shop / ".venv", f"{shop}/build\n")
    done = run(shop, "python use.py", "--with", ".venv")
    assert done.returncode == NOT and "build/demo" in done.stderr


def test_a_package_that_the_commit_forgets_is_missing(shop):
    (shop / "lib2/more").mkdir(parents=True)
    (shop / "lib2/more/__init__.py").write_text("")
    install(shop / ".venv", f"{shop}/src\n{shop}/lib2\n")
    assert run(shop, 'python -c "import more"', "--with", ".venv").returncode == FAILED


def test_the_copy_looks_clean_with_an_environment_in_it(shop):
    assert run(shop, 'test -z "$(git status --porcelain | grep -v "^M  use.py")"', "--with", ".venv").returncode == OK


@pytest.mark.parametrize("form", ["#!{python}\n", "#!/bin/sh\n'''exec' '{python}' \"$0\" \"$@\"\n' '''\n", "#!{up}/bin/python3 -E\n"])
def test_a_script_starts_the_python_of_the_copy(tmp_path, form):
    before, now = tmp_path / "env", tmp_path / ("a b" if "'''" in form else "new")
    (before / "bin").mkdir(parents=True)
    script = form.format(python=before / "bin/python", up=f"{tmp_path}/x/../env").encode() + b"print()\n"
    (tmp_path / "x").mkdir()
    said = P._started_by(script, str(before), str(now))
    assert str(now).encode() + b"/bin/python" in said and str(before).encode() not in said and said.endswith(b"print()\n")


@pytest.mark.parametrize("name", ["with space", "x" * 130])
def test_a_path_that_a_first_line_cannot_hold(tmp_path, name):
    for folder in ("env", name):
        (tmp_path / folder / "bin").mkdir(parents=True)
        (tmp_path / folder / "bin/python").symlink_to(sys.executable)
    script = tmp_path / name / "bin/tool"
    script.write_bytes(P._started_by(f"#!{tmp_path}/env/bin/python\nimport sys\nprint(sys.executable, sys.argv[1])\n".encode(), f"{tmp_path}/env", str(tmp_path / name)))
    script.chmod(0o755)
    done = subprocess.run([script, "given"], capture_output=True, text=True)
    assert done.stdout.strip().endswith(f"{name}/bin/python given"), done.stderr


def test_the_script_of_another_python_stays(tmp_path):
    for script in (b"#!/usr/bin/env python3\n", b"#!/opt/other/bin/python\nx\n", b"echo /a/python\n", b""):
        assert P._started_by(script, str(tmp_path / "env"), str(tmp_path / "new")) == script


@pytest.mark.parametrize("command", ["env -i {0}/.venv/bin/tool", "cd {0} && env -i .venv/bin/python use.py", "env -i '{0}/.venv/bin/python' use.py;true&&{0}/.venv/bin/tool"])
@pytest.mark.parametrize("spelled", ["as git does", "with another name", "from home"])
def test_the_full_path_of_the_shared_folder_stands_for_the_copy(shop, tmp_path, command, spelled):
    (tmp_path / "other-name").symlink_to(shop)
    name = {"as git does": str(shop), "with another name": str(tmp_path / "other-name"), "from home": f"$HOME/{shop.name}"}[spelled]
    given = {"env": {"HOME": str(shop.parent), **({"PWD": name} if spelled == "with another name" else {})}}
    if spelled == "from home":
        command = command.replace("'", "")
    done = run(shop, command.format(name), "--with", ".venv", **given)
    assert done.returncode == OK and "stands for the copy" in done.stderr, done.stderr
    if ".venv/bin/tool" not in command:
        edit(shop, A, "== 1", "== 2", "use.py")
        assert run(shop, command.format(name), "--with", ".venv", **given).returncode == FAILED
    done = run(shop, command.format(name), **given)
    assert done.returncode == NOT and "--with .venv" in done.stderr


def test_an_environment_elsewhere_by_its_full_path_is_the_one_of_the_check(shop, tmp_path):
    elsewhere = tmp_path / "env"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(elsewhere)], check=True)
    install(elsewhere, f"{shop}/src\n")
    given = {**active(elsewhere), "UV_PROJECT_ENVIRONMENT": str(elsewhere)}
    done = run(shop, f'env -i {elsewhere}/bin/python use.py && test "$VIRTUAL_ENV" != "$REAL" && test "$UV_PROJECT_ENVIRONMENT" = "$VIRTUAL_ENV" '
                     '&& test "$(command -v python)" = "$VIRTUAL_ENV/bin/python"', env={**given, "REAL": f"{tmp_path}/x/../env"})
    assert done.returncode == OK, done.stderr


def test_one_environment_under_two_names_is_the_one_of_the_check(shop, tmp_path):
    (tmp_path / "link").symlink_to(shop / ".venv")
    done = run(shop, 'test "$VIRTUAL_ENV" = "$PWD/.venv" && test "$(command -v python)" = "$PWD/.venv/bin/python"',
               env={**active(shop / ".venv"), "VIRTUAL_ENV": str(tmp_path / "link")})
    assert done.returncode == OK, done.stderr


def test_variables_name_the_copy(shop, tmp_path):
    (shop / "build").mkdir()
    script = tmp_path / "script"                    # where the full path keeps its meaning
    script.write_text(f'test "$FOLDER" = "$PWD" && test "$MORE" = "--root=$PWD/src:{shop}/build/x:{shop}-old" && test "$HOME" = "{shop}"\n')
    env = {"FOLDER": str(shop), "MORE": f"--root={shop}/src:{shop}/build/x:{shop}-old", "HOME": str(shop)}
    done = run(shop, f"sh {script}", env=env)
    assert done.returncode == OK, done.stderr


def test_without_the_variables_of_the_check_a_shared_file_is_still_reported(shop, tmp_path):
    script = tmp_path / "script.py"
    script.write_text(f"open({str(shop / 'src/demo/__init__.py')!r})\n")
    done = run(shop, f"env -i .venv/bin/python {script}", "--with", ".venv")
    assert done.returncode == NOT and "src/demo/__init__.py" in done.stderr


def test_the_watch_in_an_environment_never_makes_a_command_fail(shop):
    command = "for s in .venv/lib/python*/site-packages/_masons_mark_watch.json; do echo '{' > $s; done; env -i .venv/bin/python -c 'print(1)' 2>&1 | grep -c . | grep -qx 1"
    assert run(shop, "MASONS_MARK_CHECK= && " + command, "--with", ".venv").returncode == OK


@pytest.mark.parametrize("name, who", [("pyproject.toml", A), ("pyproject.toml", B), ("sub/requirements-dev.txt", B), ("notes.txt", B)])
def test_a_changed_list_of_packages_is_mentioned(shop, name, who):
    (shop / "sub").mkdir()
    (shop / name).write_text("one\n")
    git(shop, "add", name)
    git(shop, "commit", "-qm", "list")
    assert "installed now" not in run(shop, "true", "--with", ".venv").stderr
    if who == B:
        (shop / "sub/requirements.txt").write_text("new\n")
        assert "sub/requirements.txt has uncommitted changes" in run(shop, "true", "--with", ".venv").stderr, "also a new one"
        (shop / "sub/requirements.txt").unlink()
    edit(shop, who, "one\n", "two\n", name)
    done = mm(shop, "check", "--with", ".venv", "--run", "true", "--", "use.py", *([name] if who == A else []), env=as_session(A))
    assert done.returncode == OK and (f"{name} has uncommitted changes" in done.stderr) == (name != "notes.txt"), done.stderr
    nothing_active = {"PATH": f"{Path(shutil.which('git')).parent}:/usr/bin:/bin", "VIRTUAL_ENV": "", "UV_PROJECT_ENVIRONMENT": ""}
    assert "installed now" not in run(shop, "true", env=nothing_active).stderr


def test_paths_are_replaced_whole():
    moves = P.Moves("/a/shop", "/copy", lambda rel: False)
    moves.add("/copy", "/a/shop")
    moves.add("/made/.venv", "/a/shop/.venv")
    given = b'"/a/shop/src" /a/shop-old /a/shop.bak /a/shop2 /a/shop/.venv/bin:/a/shop'
    assert moves.text(given) == b'"/copy/src" /a/shop-old /a/shop.bak /a/shop2 /made/.venv/bin:/copy'


# ── node_modules, files and other folders ────────────────────────────────────


@pytest.mark.parametrize("absolute", [False, True])
def test_a_package_of_this_repository_in_node_modules_is_the_one_of_the_copy(shop, absolute):
    (shop / "packages/mine").mkdir(parents=True)
    (shop / "packages/mine/index.js").write_text("mine\n")
    git(shop, "add", "packages")
    git(shop, "commit", "-qm", "packages")
    edit(shop, B, "mine\n", "mine and of B\n", "packages/mine/index.js")
    (shop / "node_modules/@us").mkdir(parents=True)
    (shop / "node_modules/plain").mkdir()
    (shop / "node_modules/plain/index.js").write_text("plain\n")
    (shop / "node_modules/.cache").mkdir()
    (shop / "node_modules/.cache/x").write_text("cached\n")
    (shop / "node_modules/@us/mine").symlink_to(shop / "packages/mine" if absolute else "../../packages/mine")
    done = run(shop, "grep -qx mine node_modules/@us/mine/index.js && grep -q plain node_modules/plain/index.js && rm -r node_modules/plain "
                     "&& echo x > node_modules/.cache/x", "--with", "node_modules")
    assert done.returncode == OK, done.stderr
    assert (shop / "node_modules/plain/index.js").exists() and (shop / "node_modules/.cache/x").read_text() == "cached\n"


def test_a_file_and_a_folder_come_along_only_when_named(shop):
    (shop / ".env").write_text("y\n")
    (shop / "data").mkdir(mode=0o700)
    (shop / "data/x").write_text("x\n")
    (shop / "data").chmod(0o500)
    command = "test -e data/x && test -e .env"
    assert run(shop, command).returncode == FAILED
    assert run(shop, command + " && echo z > .env && rm -f data/x", "--with", "data", "--with=.env").returncode == OK
    assert (shop / ".env").read_text() == "y\n" and (shop / "data/x").read_text() == "x\n"
    assert (shop / "data").stat().st_mode & 0o777 == 0o500


def test_what_a_command_writes_into_a_folder_that_came_along_stays_in_the_copy(shop):
    (shop / "data/deep").mkdir(parents=True)
    (shop / "data/deep/x").write_text("real\n")
    assert run(shop, "echo test > data/deep/x && test -z \"$(git status --porcelain | grep -v '^M  use.py')\"", "--with", "data").returncode == OK
    assert (shop / "data/deep/x").read_text() == "real\n"


def test_what_came_along_is_no_new_file_in_the_copy(shop):
    (shop / ".git/info/exclude").write_text("lo cal*\n")
    (shop / "lo cal[1]").mkdir()
    (shop / "lo cal[1]/x").write_text("x\n")
    assert run(shop, 'test -e "lo cal[1]/x" && test -z "$(git status --porcelain | grep -v "^M  use.py")"', "--with", "lo cal[1]").returncode == OK


def test_what_the_commit_has_or_nobody_has_cannot_be_named(shop):
    for name, why in (("src", "part of the commit"), ("nothing", "no such file")):
        done = run(shop, "true", "--with", name)
        assert done.returncode == NOT and why in done.stderr


# ── another disk ─────────────────────────────────────────────────────────────


def test_without_hard_links_the_files_are_copied(shop, tmp_path, monkeypatch):
    def another_disk(*_):
        raise OSError(errno.EXDEV, "another disk")
    monkeypatch.setattr(P.os, "link", another_disk)
    copy = tmp_path / "copy"
    (copy / "src/demo").mkdir(parents=True)
    moves = P.Moves(str(shop), str(copy), lambda rel: False)
    moves.add(str(copy), str(shop))
    P.take(str(shop / ".venv"), str(copy / ".venv"), moves)
    assert moves.copied and (site(copy / ".venv") / "other/__init__.py").read_text() == "Y = 1\n"
    assert (site(copy / ".venv") / "demo.pth").read_text() == f"{copy}/src\n"


def test_the_copy_goes_to_the_disk_of_the_repository_if_there_is_a_folder_for_it(tmp_path, monkeypatch):
    shared, first, cache = (tmp_path / n for n in ("shared", "first", "cache"))
    for folder in (shared, first, cache):
        folder.mkdir()
    monkeypatch.setattr(check.tempfile, "gettempdir", lambda: str(first))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    assert Path(check._home(str(shared))).parent == first
    stat, other = os.stat, type("Stat", (), {"st_dev": -1})
    monkeypatch.setattr(check.os, "stat", lambda p, *a, **k: other if str(p) == str(first) else stat(p, *a, **k))
    assert Path(check._home(str(shared))).parent == cache / "masons-mark"
