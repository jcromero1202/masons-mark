"""What a shell command can do to the files of a repository, read from its text.

Turn-taking (``masons_mark.turns``) uses the answer for two things only: to stop a command
before it writes a file another session is writing, and to leave a command that cannot have
written a file out of the list of possible writers. Who wrote a file is decided from the
disk, never from this text. The default is "anything": a program it does not know, or text
that ``masons_mark.lexer`` cannot divide for certain, may write any file.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import sys
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from glob import glob
from pathlib import Path
from typing import TypeVar

from . import code, lexer
from .lexer import LIVE, Command, hidden, shown

READS, NAMED, ANYTHING = code.READS, code.NAMED, code.ANYTHING   # only reads; writes files the text names; may write any file
MAX_SCRIPT_CHARS = 100_000
READ_SECS = 2.0   # a command that takes longer to read may do anything
_T = TypeVar("_T")

#: Programs that leave repository files alone, apart from a redirect, which is read separately.
READERS = frozenset("""
 [ [[ : ag awk base64 basename break bzcat cat cd cmp column comm continue curl cut date
 declare df diff dig dirname docker done du echo egrep esac exit export false fgrep fi file fold free
 gawk getent gh grep gzip head hostname id ip journalctl jq kill less local ls lsof masons-mark
 md5sum mkdir mktemp more mypy nl nproc od paste pgrep ping pkill podman popd printf ps psql pushd pwd pyflakes
 pyright pytest read readlink realpath return rev rg rmdir seq set sha1sum sha256sum shasum shift
 sleep sort source . ssh stat strings sw_vers systemctl tac tail test tmux top tr trap true tsc type
 ulimit umask uname uniq unset uptime wait wc which whoami yq zcat zgrep
""".split())
#: How some of them do write files after all.
READER_WRITES = {name: re.compile(how) for names, how in {
    "yq": r"\s(?:-\w*i|--inplace)", "tsc": r"^(?!.*--noEmit)", "gzip": r"^(?!.*\s-\w*[clt])",
    "gh": r"\s(?:--)?(?:checkout|clone|cp|develop|download|sync)\b", "docker podman": r"\s(?:run|exec|compose|cp|build|start)\b",
    "base64 less more": r"\s(?:-\w*[oO]|--(?:o|log|LOG))", "rg": r"\s--pre\b", "ssh": r"\s-\w*E",
    "pytest mypy pyright": r"\s--(?!(?:co(?:llect-only)?|no-\S+|tb|lf|ff|sw|last-failed|failed-first|stepwise|maxfail|durations"
                           r"|deselect|ignore|color|strict\S*|timeout|show-\S+|python-version|config-file|version|help|quiet|verbose|exitfirst)(?:=|\s|$))",
    "source .": r"^\S+\s(?!\S*(?:venv/bin/activate|\.env)$)", "trap": r"^\S+\s+[^-\s]", "diff": r"\s--o",
    "psql": r"\s(?:-\w*[oLf]|--(?:output|log|file))|\\(?:o|g\w*|copy|w|i\w*|!)",
    "tmux": r"^\S+\s+(?!ls$|list-|capture-pane|display|has-session|show)"}.items() for name in names.split()}
_AWK_WRITES = re.compile(r"\A(?:(?!print).)*print.*>|(?<!\|)\|(?!\|)|\bsystem\b|@", re.DOTALL)
_AWK_OPTION = re.compile(r"-[Fv].+|--(?:field-separator|assign)=.+|--version|--posix|--re-interval|--", re.DOTALL)
_RUFF_WRITES = re.compile(r"--(?:fix|fix-only|add-noqa)")
_RUFF_READS = re.compile(r"--(?:check|diff|no-fix|show-fixes|(?:no-)?unsafe-fixes|(?:extend-)?(?:select|ignore|exclude)|output-format|statistics|quiet|verbose"
                         r"|silent|no-cache|exit-zero|(?:no-)?preview|target-version|line-length|force-exclude|isolated|version|help)(?:=.*)?|-[qvsenhV]+")
#: `cargo` and `go` without one of these may write a lock file, a program or a report.
_CARGO_READS = re.compile(r"cargo (?:test|build|check|clippy)\b(?=.*\s--(?:locked|frozen)\b)(?!.*\s--fix\b)", re.DOTALL)
_GO_READS = re.compile(r"go (?:vet|test)\b(?:\s+(?:-(?:v|race|short|count=\d+|run=\S+|timeout=\S+)|[^-\s]\S*))*")
#: Python modules run with `python -m` that leave repository files alone.
READER_MODULES = frozenset({"pytest", "unittest", "json.tool", "py_compile", "pyflakes", "mypy", "site",
                            "masons_mark", "compileall"})
WRITERS = frozenset({"tee", "truncate", "rm", "cp", "mv", "touch", "ln", "install", "chmod"})
#: Writers whose last argument alone is the file they write, or the folder they write into.
COPIERS = frozenset({"cp", "mv", "ln", "install"})
_COPY_OPTION = re.compile(r"-[aCDdfHiLnPpRrsuvx]+|--(?:archive|force|no-clobber|preserve\S*|recursive|symbolic|update|verbose|mode=\S+)")
#: Writers that change what a link points at, not the link.
THROUGH_LINKS = frozenset({"tee", "truncate", "touch", "cp", "install", "chmod"})
GIT_READERS = frozenset("""
 add archive blame branch bundle cat-file check-ignore commit config describe diff fetch for-each-ref
 grep hash-object log ls-files ls-remote ls-tree merge-base push read-tree reflog remote rev-list
 rev-parse shortlog show status tag worktree
""".split())
#: Words that only run what follows them.
KEYWORDS = frozenset({"{", "!", "if", "then", "elif", "else", "do", "while", "until", "time", "nice",
                      "timeout", "env", "command", "exec", "sudo", "nohup", "setsid", "stdbuf", "uv", "uvx",
                      "run", "npx", "poetry", "pipenv"})
TAKES_VALUE = frozenset({"--project", "--with", "--group", "--python", "--extra", "-u"})
_SKIP_WORD = re.compile(r"\w+=.*|-?\d+[smh]?|--?\w[\w-]*(?:=\S*)?|}", re.DOTALL)
_CLUSTER = {"curl": re.compile(r"-[0-9#aBfgGiIjkLlnNpqRsSvZ]*([oODcKJ])(.*)", re.DOTALL),
            "sort": re.compile(r"-[bdfghiMnRrVcCmsuz]*(o)(.*)", re.DOTALL)}
_CURL_WRITES = re.compile(r"--(?:remote-|dump-header|cookie-jar|trace|stderr|config|output-dir|etag-save|libcurl|hsts|alt-svc)")

#: One command of a `sed` script that only prints or changes the text: its lines, and what it does to them.
_SED_LINES = r"(?:\d+(?:~\d+)?|\$|/(?:\\.|[^/\\\n\[]|\[[^/\]\n\\]+\])*/I?)"
_SUBSTITUTE = r"s(?P<by>[^\w\s\\\[])(?:\\.|\[(?:(?!(?P=by))[^\]\n\\])+\]|(?!(?P=by))[^\\\n\[])*(?P=by)(?:\\.|(?!(?P=by))[^\\\n])*(?P=by)"
_SED_READS = re.compile(rf"\s*(?:{_SED_LINES}\s*(?:,\s*(?:{_SED_LINES}|\+\d+)\s*)?)?!?\s*"
                        rf"(?:{_SUBSTITUTE}[gpI\d]*|[pdDPhHgGxNn=]|[qQ]\s*\d*|[{{}}]|[btT:]\s*\w*(?=\s*(?:[;\n}}]|$)))\s*(?:;|\n|(?=}})|(?<=[{{}}])|$)", re.DOTALL)
_SED_NUMBERS = re.compile(r"(?:\d+|\$)(?:,\+?(?:\d+|\$))?p")   # `sed -n "$from,${to}p"`
_PERL_READS = re.compile(rf"\s*{_SUBSTITUTE}[gimsx]*\s*(?:;|\n|$)", re.DOTALL)
_PERL_RUNS = re.compile(r"[@$%]\s*\{|\(\?\??\{")   # code inside a pattern or its replacement
_PERL_WRITES = re.compile(r"\b(?:chmod|copy|dbmopen|do|eval|exec|link|move|open|rename|require|symlink|sysopen|system|truncate|unlink|use|utime|qx)\b"
                          r"|`|\^I|\W\w*e\w*\s*(?:;|}|$)")
_PATH_IN_CODE = re.compile(r"(?<=['\"])[\w.@+/-]{3,300}(?=['\"])")
_CODE_READ_OPEN = re.compile(r"(?<!\.)\bopen\((?:[^()\n,]|\([^()\n]*\))*(?:,\s*(?:mode=)?['\"]r[bt]?['\"]|,\s*(?:encoding|errors|newline)=[^,()\n]+)*\)"
                             r"|\.open\((?:\s*(?:mode=)?['\"]r[bt]?['\"])?(?:,?\s*(?:encoding|errors|newline)=[^,()\n]+)*\)")
_CODE_WRITES = re.compile(r"write_text|write_bytes|\.write\(|\.writelines\(|\.touch\(|\.unlink\(|\.rename\(|\.rmdir\(|\.chmod\("
                          r"|os\.(?:remove|replace|rename|unlink|truncate|chmod)|\bdump\(|\bopen\(")
_WHOLE_TREE = re.compile(r"(?:stash(?!\s+(?:list|show|drop|pop|apply|branch)\b)|reset\s+--(?:hard|merge|keep)"
                         r"|clean\s+-\w*f|checkout\s+(?:-f\s+)?(?:--\s+)?\.(?:\s|$)|restore\s+(?:-\S+\s+)*\.(?:\s|$))")
_ROOT = "@checkout@"   # stands for the repository's absolute path in code, whose own characters must not be read


@dataclass
class Reach:
    level: int
    names: set[str] = field(default_factory=set)   # repository-relative files or folders it writes
    hints: set[str] = field(default_factory=set)   # folders a script mentions: a possible writer, never a reason to refuse
    whole_tree: bool = False                       # `git stash`, `git reset --hard` and the like


def _full(path: str, cwd: str) -> str:
    """The absolute path. Folders are followed, the last component is not: a link is itself and
    not what it points at."""
    full = os.path.join(cwd, os.path.expanduser(path)).rstrip("/") or "/"
    head, tail = os.path.split(full)
    return os.path.realpath(full) if tail in ("", ".", "..") else os.path.join(os.path.realpath(head), tail)


def _within(full: str, root: str) -> str | None:
    real_root = os.path.realpath(root)
    if full == real_root or not full.startswith(real_root + os.sep):
        return None
    rel = os.path.relpath(full, real_root)
    return None if rel == ".git" or rel.startswith(".git" + os.sep) else rel


def relative(path: str, cwd: str, root: str) -> str | None:
    """`path` as a repository-relative name, or None when it lies outside the repository."""
    return _within(_full(path, cwd or root), root)


def covers(name: str, rel: str) -> bool:
    """Whether a name a command gives (a file or a folder) can stand for this file."""
    return rel == name or rel.startswith(name.rstrip("/") + "/")


def _settled(word: str, cwd: str) -> str:
    """`app/[slug]/page.tsx` without quotes means the file of that name when the pattern fits nothing."""
    if "[" in word and not re.search(r"[$*?`{]", word):
        name = os.path.join(cwd, os.path.expanduser(word))
        if not glob(shown(name)) and os.path.lexists(shown(name)):
            return lexer.without_globs(word)
    return word


def _start(commands: Sequence[Command], cwd: str) -> tuple[Command | None, str]:
    """The `cd` a command opens with, and the folder everything after it runs in."""
    for n, c in enumerate(commands):
        if c.outputs or c.before in ("|", "|&", "||"):
            break   # its files are written in the old folder; a pipe's `cd` moves nothing; `||` may not run it
        if c.top and c.words[:1] == ["cd"] and c.after in ("&&", ";", "\n", "||", ""):
            to = _settled(c.words[-1], cwd) if len(c.words) == 2 else "$"
            if next((d.after for d in commands[n:] if d.top and d.after not in ("&&", "||", "|", "|&")), "") == "&":
                break   # the whole line runs in the background, its `cd` as well
            folder = os.path.normpath(os.path.join(cwd, os.path.expanduser(shown(to))))
            return (c, folder) if to != "-" and not LIVE.search(to) and os.path.isdir(folder) else (None, cwd)
        if c.words[:1] != ["set"] and not (c.top and all(re.match(r"(?:\w+=|export$)", w) for w in c.words)):
            break
    return None, cwd


def start_dir(command: str, cwd: str) -> str:
    """Where a command that opens with `cd <folder> &&` does its work."""
    return _in_time(lambda: _start(lexer.read(command) or (), cwd)[1], cwd)


class _Slow(BaseException):
    """Reading took too long. Nothing on the way may take it for an error of its own."""


def _in_time(work: Callable[[], _T], otherwise: _T) -> _T:
    """The result of `work`, or `otherwise` after READ_SECS. The hook that waits for it has a time limit,
    and no pattern, file or text in a command may use that up."""
    if threading.current_thread() is not threading.main_thread():
        return work()   # only there can a signal interrupt it

    def stop(*_: object) -> None:
        raise _Slow

    before = signal.signal(signal.SIGALRM, stop)
    try:
        try:
            signal.setitimer(signal.ITIMER_REAL, READ_SECS)
            return work()
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except _Slow:
        return otherwise
    finally:
        signal.signal(signal.SIGALRM, before if before is not None else signal.SIG_DFL)


def _only(script: str, step: re.Pattern[str]) -> bool:
    """Whether a script is made of these steps and nothing else."""
    at = 0
    while script[at:].strip():
        if not (m := step.match(script, at)) or m.end() == at:
            return False
        at = m.end()
    return True


class _Reader:
    def __init__(self, cwd: str, root: str, moves: bool) -> None:
        self.cwd, self.root = cwd, root
        self.moves = moves   # it changes folder midway, so a relative name is not where it seems to be
        self.level, self.names, self.hints, self.whole_tree = READS, set(), set(), False
        self.scripts: dict[str, str | None] = {}   # files this command writes itself, and then may run
        self.links: set[str] = set()               # names that this command may turn into links

    # ── names ────────────────────────────────────────────────────────────

    def lost(self, word: str) -> bool:
        return self.moves and not word.startswith(("/", "~"))

    def outside(self, word: str) -> bool:
        """An absolute path that is certainly not in the repository, nor a folder around it, variables and all."""
        fixed = shown(LIVE.split(word, maxsplit=1)[0])
        if not fixed.startswith("/") or ".." in word:
            return False
        head, tail = os.path.split(fixed)
        full, root = os.path.join(os.path.realpath(head), tail), os.path.realpath(self.root)
        if fixed == word:
            full = os.path.realpath(fixed)
            return not (root + os.sep).startswith(full.rstrip("/") + os.sep) and not full.startswith(root + os.sep)
        return not root.startswith(full) and not full.startswith(root + os.sep)

    def write(self, words: Iterable[str], through: bool = False) -> None:
        """These files, or everything in these folders, are written."""
        for word in words:
            word = _settled(word, self.cwd)
            if LIVE.search(word) or self.lost(word):
                self.level = self.level if self.outside(word) else ANYTHING
                continue
            full, root = _full(shown(word), self.cwd), os.path.realpath(self.root)
            self.scripts[full] = None   # not read here, and it may run
            if any(covers(link, full) and (through or link != full) for link in self.links):
                self.level = ANYTHING
            for path in {full, os.path.realpath(full)} if through else {full}:
                if (root + os.sep).startswith(path.rstrip("/") + os.sep):
                    self.level = ANYTHING
                elif rel := _within(path, self.root):
                    self.names.add(rel)
                    self.level = max(self.level, NAMED)

    # ── code ─────────────────────────────────────────────────────────────

    def judge(self, text: str, folder: str) -> tuple[int, set[str]]:
        """What Python text can do. It looks for its modules in `folder` first."""
        return code.judge(text, (folder, self.cwd, self.root, os.path.join(self.root, "src"))) if len(text) <= MAX_SCRIPT_CHARS else (ANYTHING, set())

    def python_text(self, text: str, known: bool, guess: bool = True) -> None:
        """Python text that this command holds itself, with the paths it names. `guess`: also those it may write."""
        level, written = self.judge(text, self.cwd) if known else (ANYTHING, set())
        self.level = max(self.level, level)
        if level == NAMED:
            self.write(map(hidden, written), through=True)
        if level < ANYTHING or not guess or len(text) > MAX_SCRIPT_CHARS:
            return
        if _CODE_WRITES.search(_CODE_READ_OPEN.sub("", text)) or re.search(r"\bexec\(\s*open", text):
            # Which of the paths in the text it writes cannot be known, so all of them count.
            for spelling in sorted({self.root, os.path.realpath(self.root)}, key=len, reverse=True):
                text = text.replace(spelling + "/", _ROOT + "/")
            for path in set(_PATH_IN_CODE.findall(text)):
                real = path.replace(_ROOT, self.root)
                rel = None if self.lost(real) else relative(real, self.cwd, self.root)
                if rel and os.path.isdir(os.path.join(self.root, rel)):
                    self.hints.add(rel)
                elif rel and (Path(rel).suffix or "/" in path or os.path.isfile(os.path.join(self.root, rel))):
                    self.write([hidden(real)], through=True)

    def script(self, word: str) -> None:
        """A script it runs. Its arguments are not known to it, so one on disk that writes may write anything."""
        full = _full(shown(word), self.cwd)
        if LIVE.search(word) or self.lost(word):
            self.level = ANYTHING
        elif written := [k for k in self.scripts if covers(k, full)]:   # what is on disk now is not what will run
            text = self.scripts[full] if written == [full] else None
            self.python_text(text or "", text is not None)
        else:
            text = "exec("
            if full.endswith(".py") and os.path.isfile(full):   # opening a pipe would wait for its writer
                with contextlib.suppress(OSError, ValueError), open(full, encoding="utf-8") as handle:
                    text = handle.read(MAX_SCRIPT_CHARS + 1)
            self.level = max(self.level, READS if self.judge(text, os.path.dirname(full))[0] == READS else ANYTHING)

    # ── commands ─────────────────────────────────────────────────────────

    def command(self, c: Command, fed: Command | None) -> None:
        """One simple command. `fed`: the one whose output it reads."""
        words = _words(c.words)
        self.write(c.outputs, through=True)
        if c.documents and len(c.outputs) + len(words) == 2 and not c.appends and words[0] in ("cat", "tee"):
            to = _settled((c.outputs or words[1:])[0], self.cwd)
            if not (LIVE.search(to) or self.lost(to)) and len(c.documents) == 1:
                if words[0] == "tee":
                    self.write([to], through=True)
                text, known = c.documents[0]
                self.scripts[_full(shown(to), self.cwd)] = text if known else None
                return
        if not words or words[0] in ("for", "case", "select"):
            return
        if c.words[:1] == ["command"] and c.words[1:2] in (["-v"], ["-V"]):
            return
        self.program(words, c, fed)

    def program(self, words: list[str], c: Command, fed: Command | None) -> None:
        name, rest = words[0], words[1:]
        if LIVE.search(name) and name not in ("[", "[["):
            self.level = ANYTHING
            return
        if "/" in name:
            if not (self.outside(name) or re.search(r"venv/bin/[^/]+$|node_modules/\.bin/[^/]+$", name)):
                self.level = ANYTHING   # a script or a program of the repository
                return
            name = name.rsplit("/", 1)[-1]
        text = " ".join([name, *map(shown, rest)])
        plain = _arguments(rest)
        if name == "xargs":   # which files, only its input knows
            inner = _Reader(self.cwd, self.root, self.moves)
            if inside := _words(rest):
                inner.program(inside, Command(), None)
            self.level = max(self.level, ANYTHING if inner.level else READS)
        elif name == "tar":
            self.tar(rest)
        elif name in ("bash", "sh", "node") and rest[:1] in (["-n"], ["--check"]):
            pass
        elif name in ("bash", "sh", "zsh", "dash") and len(rest) > 1 and re.fullmatch(r"-[a-z]*c", rest[0]):
            self.shell_text(rest[1])
        elif name == "find":
            if re.search(r"-delete|-exec|-ok|-fprint|-fls", text):
                self.level = ANYTHING
        elif name in ("curl", "sort"):
            self.outputs_of(name, rest)
        elif name in ("awk", "gawk"):
            given = list(rest)
            while given and given[0].startswith("-"):
                word = given.pop(0)
                if word in ("-F", "-v") and given:
                    given.pop(0)
                elif not _AWK_OPTION.fullmatch(word):
                    self.level = ANYTHING
            if not given or "$" in given[0].replace(hidden("$"), "") or _AWK_WRITES.search(shown(given[0])):
                self.level = ANYTHING
        elif name == "mktemp":
            if not all(self.outside(w) for w in plain):
                self.level = ANYTHING
        elif name == "uniq" and (len(plain) > 1 or any(LIVE.search(w) for w in plain)):
            self.level = ANYTHING   # the second name is where it writes
        elif name in READERS:
            if name in READER_WRITES and READER_WRITES[name].search("\n".join([text, *(d for d, _ in c.documents)])):
                self.level = ANYTHING
        elif name == "git":
            self.git(rest)
        elif name == "ruff":
            options = [w for w in rest if w.startswith("-") and w != "-"]
            if not {"--check", "--diff"} & {*rest} and (plain[:1] == ["format"] or any(_RUFF_WRITES.fullmatch(w) for w in options)):
                self.write(plain[1:])
                self.level = ANYTHING
            elif not all(_RUFF_READS.fullmatch(w) for w in options):
                self.level = ANYTHING
        elif _CARGO_READS.match(text) or _GO_READS.fullmatch(text):
            pass
        elif name in ("sed", "gsed", "perl"):
            self.edit(name, rest)
        elif name in WRITERS and plain:
            if name in COPIERS:
                self.copy(name, rest, plain)
            else:
                if name == "chmod" and (len(plain) < 2 or any(re.match(r"-(?![Rvcf]+$)", w) for w in rest)):
                    self.level = ANYTHING   # `chmod -x f`: the mode looks like an option
                elif name == "chmod":
                    plain = plain[1:]
                self.write(plain, through=name in THROUGH_LINKS)
        elif re.fullmatch(r"python[\d.]*", name):
            self.python(rest, c, fed)
        else:
            self.level = ANYTHING

    def shell_text(self, word: str) -> None:
        if LIVE.search(re.sub(r"[*?\[{]", "", word)) or self.moves:
            self.level = ANYTHING
            return
        seen = _reach(shown(word), self.cwd, self.root)
        self.level = max(self.level, seen.level)
        self.names |= seen.names
        self.hints |= seen.hints
        self.whole_tree = self.whole_tree or seen.whole_tree

    def tar(self, rest: list[str]) -> None:
        mode, into, archive = "", "", ""
        for n, word in enumerate(rest):
            after = "".join(rest[n + 1:n + 2])
            if word in ("-C", "--directory"):
                mode += "?" if into else ""
                into = after
            elif m := re.fullmatch(r"--directory=(.+)|-C(.+)", word, re.DOTALL):
                into = m[1] or m[2]
            elif m := re.fullmatch(r"-?([a-zA-Z]+)", word) if not n or word.startswith("-") else None:
                mode += m[1]
                archive = after if word.endswith("f") else archive
            elif word.startswith("--") and not re.match(r"--(?:exclude|strip-components|transform)=", word):
                mode += "?"
        if re.fullmatch(r"[tvzjJf]*t[tvzjJf]*", mode) or (archive == "-" and re.fullmatch(r"[cvzjJf]*c[cvzjJf]*", mode)):
            return
        if not self.outside(into if re.fullmatch(r"[xvzjJfpk]*x[xvzjJfpk]*", mode) else
                            archive if re.fullmatch(r"[cvzjJfhp]*c[cvzjJfhp]*", mode) else ""):
            self.level = ANYTHING

    def outputs_of(self, name: str, rest: list[str]) -> None:
        to, given = [], iter(rest)
        for word in given:
            if m := _CLUSTER[name].fullmatch(word):
                if m[1] != "o":
                    self.level = ANYTHING
                else:
                    to.append(m[2] or next(given, "$"))
            elif word.startswith("--o"):
                if not re.match(r"--output(?:=|$)", word):
                    self.level = ANYTHING
                else:
                    to.append(word.partition("=")[2] or next(given, "$"))
            elif name == "curl" and _CURL_WRITES.match(word):
                self.level = ANYTHING
        self.write((w for w in to if w != "-"), through=True)

    def edit(self, name: str, rest: list[str]) -> None:
        """`sed` and `perl`: with `-i` they write the files after their script, which itself may write others."""
        scripts, files, given, unread, inside, backup = [], [], False, False, False, False
        words = iter(rest)
        for word in words:
            if inside and backup is None:   # on macOS `sed -i -e ...` keeps the old file as `f-e`
                backup = sys.platform == "darwin" and name == "sed" and word.startswith("-")
            if m := re.fullmatch(r"-(?!M|\w*[iI])\w*([ef])|--(expression|file)", word):
                given, script = True, next(words, "$")
                scripts.append(script)
                unread = unread or "f" in (m[1], (m[2] or "")[:1])
            elif m := re.fullmatch(r"-(?!M|\w*[iI])\w*e(.+)|--expression=(.*)", word, re.DOTALL):
                given = True
                scripts.append(m[1] or m[2])
            elif re.fullmatch(r"-\w*[iI].*|--in-place.*", word, re.DOTALL):
                inside = True
                backup = None if re.fullmatch(r"-\w*[iI]", word) else word != "--in-place"
            elif word.startswith("-") and word != "-":
                unread = unread or not re.fullmatch(r"-[nErsuzplaw0-7]+|--(?:quiet|silent|posix|regexp-extended|debug)", word)
            elif word:
                files.append(word)
        if not given:
            scripts, files = files[:1], files[1:]
            unread = unread or name == "perl"   # a file with the script
            backup = backup or (inside and scripts[:1] != [] and scripts[0].startswith("."))
        if inside:
            self.write(files)
        if unread or backup or (inside and not files) or \
                any(not _SED_NUMBERS.fullmatch(s) and ("$" in s or "`" in s or not self.edits(name, shown(s))) for s in scripts):
            self.level = ANYTHING

    @staticmethod
    def edits(name: str, script: str) -> bool:
        """Whether this script only prints or changes the text it is given."""
        if name != "perl":
            return _only(script, _SED_READS)
        return not _PERL_RUNS.search(script) and (_only(script, _PERL_READS) or not _PERL_WRITES.search(script))

    def copy(self, name: str, rest: list[str], plain: list[str]) -> None:
        """Copying or moving into a folder writes that one file in it, not everything the folder holds."""
        if name == "install" and re.match(r"-m \S+$", " ".join(rest[:2])):
            rest, plain = rest[2:], plain[1:]
        if (name == "install" and any(re.match(r"-\w*[dDs]", w) for w in rest)) or not all(_COPY_OPTION.fullmatch(w) for w in rest if w.startswith("-") and w not in ("-", "--")):
            self.level = ANYTHING
            return
        if name == "ln" and (any("$" in w for w in plain[:-1]) or any(re.match(r"-\w*n|--no", w) for w in rest)):
            self.level = ANYTHING   # an empty one is no argument, and then the last is not where it goes; `-n` replaces a link
        if name == "ln" and len(plain) == 1:
            plain = [*plain, "."]
        *sources, target = plain
        target = _settled(target, self.cwd)
        if not os.path.isdir(_full(shown(target), self.cwd)):   # or not known, and then `write` says so
            written = [target]
        else:
            # `cp -r folder/ to` copies what is in the folder on macOS, and the folder itself on Linux
            bases = ["" if name == "cp" and s.endswith("/") else os.path.basename(_settled(s, self.cwd).rstrip("/")) for s in sources]
            written = [os.path.join(target, b) if b not in ("", ".", "..") else target for b in bases]
        self.write(written, through=name in THROUGH_LINKS)
        if name == "mv" or len(plain) < 2:
            self.write(sources)
        if name == "ln" or any(LIVE.search(s) or self.lost(s) or os.path.islink(_full(shown(s), self.cwd)) for s in sources):
            self.links |= {_full(shown(w), self.cwd) for w in written}

    def git(self, rest: list[str]) -> None:
        cwd, known, away = self.cwd, True, False
        while rest and rest[0].startswith("-"):
            if rest[0] == "-C" and len(rest) > 1:
                to = _settled(rest[1], cwd)
                known = known and not away and not (LIVE.search(to) or self.lost(to))
                away = bool(LIVE.search(to)) and self.outside(to)   # somewhere, but not here; a next `-C` can lead back
                cwd, rest = os.path.realpath(_full(shown(to), cwd)), rest[2:]
            elif rest[0] in ("-c", "--git-dir", "--work-tree"):
                self.level = max(self.level, READS if rest[0] == "-c" else ANYTHING)
                rest = rest[2:]
            else:
                rest = rest[1:]
        if not rest or away or known and cwd != self.cwd and self.outside(hidden(cwd)):
            return   # another repository
        verb, plain, text = rest[0], _arguments(rest[1:]), " ".join(map(shown, rest))
        if known and _WHOLE_TREE.match(text) and relative(os.path.join(cwd, "x"), "/", self.root):   # not one around this one
            self.whole_tree = True
        if verb in GIT_READERS or (verb == "stash" and plain[:1] in (["list"], ["show"], ["drop"])):
            if "--out" in text or (verb in ("archive", "bundle", "read-tree") and re.search(r"\s(?:-\w*[ou]|create)", text)):
                self.level = ANYTHING
        elif not known:
            self.level = ANYTHING
        elif verb in ("mv", "rm") or (verb in ("restore", "checkout") and "--" in rest):
            names = _arguments(rest[rest.index("--"):]) if "--" in rest else plain
            before, self.cwd = self.cwd, cwd
            if not names or (verb != "mv" and any(LIVE.search(shown(n)) or n.startswith(":") for n in names)):
                self.level = ANYTHING   # git reads patterns itself, quoted or not
            if verb == "mv" and len(names) > 1:
                self.copy("mv", [], names)
            else:
                self.write(names)
            self.cwd = before
        else:
            self.level = ANYTHING

    def python(self, rest: list[str], c: Command, fed: Command | None) -> None:
        if rest in (["--version"], ["-V"]):
            return
        words, argument = iter(rest), False
        for word in words:
            if word in ("-W", "-X"):
                next(words, "")
            elif m := re.fullmatch(r"-[bBdEhiIOPqsSuvx]*([cm])(.*)", word, re.DOTALL):
                given = m[2] or next(words, "$")
                if m[1] == "c":
                    self.python_text(shown(given), "$" not in given and "`" not in given)
                elif given not in READER_MODULES or (given == "json.tool" and len(_arguments(list(words))) > 1):
                    self.level = ANYTHING
                return
            elif word == "-":
                argument = next(words, None) is not None   # the code comes from its input, and what follows are arguments
                break
            elif not word.startswith("-"):
                self.script(word)
                return
        texts = c.documents or (fed.documents if fed and fed.words == ["cat"] else [])
        if len(texts) != 1:
            self.level = ANYTHING
        for text, known in texts:
            self.python_text(text, known, guess=not argument)


def _arguments(words: list[str]) -> list[str]:
    """The words that are no options."""
    if "--" in words:
        at = words.index("--")
        return [*_arguments(words[:at]), *words[at + 1:]]
    return [w for w in words if w == "-" or not w.startswith("-")]


def _words(words: list[str]) -> list[str]:
    """The program and its arguments, without what merely runs it (`timeout 60 uv run python`)."""
    at = 0
    while at < len(words) and (words[at] in KEYWORDS or not words[at] or _SKIP_WORD.fullmatch(words[at])):
        at += 2 if words[at] in TAKES_VALUE else 1
    return words[at:]


def reach(command: str, cwd: str, root: str) -> Reach:
    """What `command`, run in `cwd`, can do to the repository at `root`."""
    return _in_time(lambda: _reach(command, cwd, root), Reach(ANYTHING))


def _reach(command: str, cwd: str, root: str) -> Reach:
    commands = lexer.read(command)
    if commands is None:
        return Reach(ANYTHING)
    first, folder = _start(commands, cwd or root)
    moves = any(_words(c.words)[:1] in (["cd"], ["pushd"], ["popd"]) and c is not first for c in commands)
    reader = _Reader(folder, root, moves)
    before: Command | None = None
    for c in commands:
        reader.command(c, before if before and before.after == "|" and c.before == "|" else None)
        before = c
    return Reach(reader.level, reader.names, reader.hints, reader.whole_tree)
