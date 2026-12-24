"""What a shell command can do to the files of a repository, read from its text.

Turn-taking (``masons_mark.turns``) uses the answer for two things only: to stop a command
before it writes a file another session is writing, and to leave a command that cannot have
written a file out of the list of possible writers. Who wrote a file is decided from the
disk, never from this text. The reader is a heuristic, and its default is "anything": a
program it does not know may write any file.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

READS, NAMED, ANYTHING = 0, 1, 2   # only reads; writes files the text names; may write any file
MAX_SCRIPT_CHARS = 400_000

#: Programs that leave repository files alone, apart from a redirect, which is read separately.
READERS = frozenset("""
 [ [[ : . ag awk base64 basename break bzcat cat cd chmod cmp column comm continue curl cut date
 declare df diff dig dirname docker done du echo egrep esac exit export false fgrep fi file fold free
 gawk getent gh grep gzip head hostname id ip journalctl jq kill less local ls lsof masons-mark
 md5sum mkdir mktemp more mypy nl nproc od paste pgrep ping pkill podman printf ps psql pwd pyflakes
 pyright pytest read readlink realpath return rev rg rmdir seq set sha1sum sha256sum shasum shift
 sleep sort source ssh stat strings sw_vers systemctl tac tail test tmux top tr trap true tsc type
 ulimit umask uname uniq unset uptime wait wc which whoami yq zcat zgrep
""".split())
#: How some of them do write files after all.
READER_WRITES = {
    "awk": r"\s-i\s*inplace|print[^;}]*>", "gawk": r"\s-i\s*inplace|print[^;}]*>", "yq": r"\s(?:-\w*i|--inplace)", "tsc": r"^(?!.*--noEmit)",
    "curl": r"\s(?:-\w*O|--remote-name)", "gzip": r"^(?!.*\s-\w*[clt])", "gh": r"\s(?:checkout|clone|download|sync)\b",
    "docker": r"\s(?:run|exec|compose|cp|build|start)\b", "podman": r"\s(?:run|exec|compose|cp|build|start)\b"}
#: Python modules run with `python -m` that leave repository files alone.
READER_MODULES = frozenset({"pytest", "unittest", "json.tool", "py_compile", "pyflakes", "mypy", "site",
                            "timeit", "masons_mark", "compileall"})
WRITERS = frozenset({"sed", "gsed", "perl", "tee", "truncate", "rm", "cp", "mv", "touch", "ln", "install",
                     "patch", "rsync", "dd"})
#: Writers whose last argument alone is the file they write.
LAST_ARGUMENT = frozenset({"cp", "ln", "install", "rsync"})
GIT_READERS = frozenset("""
 add archive blame branch bundle cat-file check-ignore commit config describe diff fetch for-each-ref
 grep hash-object log ls-files ls-remote ls-tree merge-base push read-tree reflog remote rev-list
 rev-parse shortlog show status tag worktree
""".split())
#: Words that only run what follows them.
KEYWORDS = frozenset({"(", "{", "!", "if", "then", "elif", "else", "do", "while", "until", "time", "nice",
                      "timeout", "env", "command", "exec", "sudo", "nohup", "setsid", "stdbuf", "uv", "uvx",
                      "run", "npx", "poetry", "pipenv"})
TAKES_VALUE = frozenset({"--project", "--with", "--directory", "--group", "--python", "-u", "-n", "-k", "-s"})

_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n(.*?)\n?[ \t]*(?<![^\n\t ])\2[ \t]*(?=\n|$)", re.DOTALL)
#: `cat > file <<'END'`: how it writes, the file, the quote, the end word, the rest of the line, the text.
_WRITTEN = re.compile(r"(?:cat|tee)\s*(>{0,2})\s*['\"]?([^\s'\"<>|;&]+)['\"]?\s*<<-?\s*(['\"]?)(\w+)\3([^\n]*)\n"
                      r"(.*?)\n[ \t]*\4[ \t]*(?=\n|$)", re.DOTALL)
_SINGLE_QUOTED = re.compile(r"""(?P<keep>"(?:\\.|[^"\\])*"|\\.)|'[^']*'""", re.DOTALL)
_PATH_IN_CODE = re.compile(r"(?<=['\"])[\w.@+/-]{3,300}(?=['\"])")
_QUOTED = r"""\$'(?:\\.|[^'\\])*'|'[^']*'|"(?:\\.|[^"\\])*"|\\."""
_NAME = rf"(?:{_QUOTED}|[^\s'\"\\|;&<>()$]|\$(?!'))+"   # one word that may be a file name, quotes and all
#: `keep` is quoted text, where neither a `#` nor a `>` means anything to the shell.
_COMMENT = re.compile(rf"(?P<keep>{_QUOTED})|(?<![^\s;|&()])#[^\n]*", re.DOTALL)
_REDIRECT = re.compile(rf"(?P<keep>{_QUOTED})|(?:(?<!\S)\d+)?(?<!>)>(?:>|\||&(?!\s*[\d-]))?[ \t]*(?P<to>{_NAME})", re.DOTALL)
_INPUT = re.compile(rf"(?P<keep>{_QUOTED})|(?:(?<!\S)\d+)?<{{1,3}}[ \t]*{_NAME}", re.DOTALL)
_OUTPUT = re.compile(rf"\s(?:-\w*o|--output)(?:[ =]\s*|(?=\S))({_NAME})", re.DOTALL)
MAX_INSIDE = 200   # more `$(...)` than this in one command are not read
_UNREADABLE = re.compile(r"[$*?`\[{]")   # the shell turns these into something else
_PIECE = re.compile(r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^;|&\n'"\\])+""", re.DOTALL)
_WORD = re.compile(r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^\s'"\\])+""", re.DOTALL)
_ASSIGN = re.compile(r"(?:^|[;&\n(])\s*(?:export\s+)?(\w+)=(?:([^\s'\"$`;&|()\\]+)|(['\"])([^'\"$`\\\n]+)\3)(?=[\s;&)]|$)")
_CD = re.compile(rf"^\s*cd\s+({_NAME})\s*(?:&&|;|\n)", re.DOTALL)
#: A quoted name with a suffix that `_PATH_IN_CODE` does not take: one with a space, or put together.
_ODD_PATH = re.compile(r"""(['"])(?=[^'"\n]*[^'"\n\w.@+/-])[^'"\n]*\.\w{1,8}\1""")
_SKIP_WORD = re.compile(r"\w+=.*|-?\d+[smh]?|--?\w[\w-]*(?:=\S*)?|[)}]+", re.DOTALL)
_CODE_READ_OPEN = re.compile(r"open\([^)\n]*,\s*(?:mode=)?['\"]rb?t?['\"]")
_CODE_WRITES = re.compile(r"write_text|write_bytes|\.write\(|\.writelines\(|\.touch\(|\.unlink\(|\.rename\(|\.rmdir\("
                          r"|os\.(?:remove|replace|rename|unlink|truncate)|json\.dump\("
                          r"|open\([^)\n]*,\s*(?:mode=)?['\"][rwax]b?\+?t?['\"]")
_CODE_FINDS = re.compile(r"sys\.argv|\bglob\(|iterdir\(|\.walk\(|listdir\(|scandir\(|import_module\(|environ|\binput\(")
_CODE_RUNS = re.compile(r"subprocess|os\.system|os\.exec|os\.spawn|os\.popen|Popen|runpy|shutil|\bexec\(|\beval\(|__import__")
_CODE_IMPORT = re.compile(r"^[ \t]*(?:from[ \t]+(\.*[\w.]*)[ \t]+import|import[ \t]+([\w., \t]+))|;[ \t]*(?:from|import)[ \t]+([\w.]+)", re.M)
_WHOLE_TREE = re.compile(
    r"\bgit\s+(?:-\S+\s+)*(?:stash(?!\s+(?:list|show|drop|pop|apply|branch)\b)|reset\s+--(?:hard|merge|keep)"
    r"|clean\s+-\w*f|checkout\s+(?:-f\s+)?(?:--\s+)?\.(?:\s|$)|restore\s+(?:-\S+\s+)*\.(?:\s|$))")
#: A command that does nothing but bring stashed changes back.
_UNSTASH = re.compile(r"\s*(?:cd\s+[^\s;&|]+\s*&&\s*)?git\s+stash\s+(?:pop|apply)(?:\s+(?:-q|--quiet|--index|[\w@{}.]+))*\s*")
_HIDE = {ord(c): 0xE000 + i for i, c in enumerate("*?[{$`")}   # to characters that no name has
_HIDE_GLOBS = {ord(c): _HIDE[ord(c)] for c in "*?[{"}           # `$` and a backtick still work in double quotes
_SHOW = {hidden: sign for sign, hidden in _HIDE.items()}
_ROOT = "@checkout@"   # stands for the repository's absolute path, whose own characters must not be read


@dataclass
class Reach:
    level: int
    names: set[str] = field(default_factory=set)   # repository-relative files or folders it writes
    hints: set[str] = field(default_factory=set)   # folders a script mentions: a possible writer, never a reason to refuse
    whole_tree: bool = False                       # `git stash`, `git reset --hard` and the like
    restores: bool = False                         # only `git stash pop`: it writes what somebody wrote before


def relative(path: str, cwd: str, root: str) -> str | None:
    """`path` as a repository-relative name, or None when it lies outside the repository. The
    last component is not followed, so a symlink is itself and not what it points at."""
    full = os.path.normpath(os.path.join(cwd or root, os.path.expanduser(_seen(path))))
    full = os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full))
    real_root = os.path.realpath(root)
    if full == real_root or not full.startswith(real_root + os.sep):
        return None
    rel = os.path.relpath(full, real_root)
    return None if rel == ".git" or rel.startswith(".git" + os.sep) else rel


def _literal(m: re.Match[str]) -> str:
    """Quoted text, with the signs that mean nothing to the shell in there put out of sight."""
    text = m[0]
    if text[0] == "$":
        return text
    return text.translate(_HIDE_GLOBS if text[0] == '"' else _HIDE)


def _seen(name: str) -> str:
    """A name with the signs that `_literal` hid."""
    return name.translate(_SHOW)


def _plain(word: str, cwd: str, root: str) -> str:
    """A word as the program gets it, without the quotes and backslashes the shell removes. What
    `_UNREADABLE` still finds in it, the shell turns into something else; `_seen` gives the real name."""
    if re.search(r"['\"\\]", word):
        word = re.sub(_QUOTED, _literal, word, flags=re.DOTALL)
        try:
            word = " ".join(shlex.split(word))
        except ValueError:
            word = word.strip("'\"")
    # `app/[slug]/page.tsx` without quotes means the file of that name, when there is one.
    if "[" in word and os.path.lexists(os.path.join(cwd, os.path.expanduser(_seen(word).replace(_ROOT, root)))):
        word = word.translate(_HIDE_GLOBS)
    return word


def _first_cd(command: str, cwd: str) -> str:
    start = _CD.match(command)
    folder = _plain(start[1], cwd, cwd) if start else ""
    return "" if _UNREADABLE.search(folder) else _seen(folder)


def start_dir(command: str, cwd: str) -> str:
    """Where a command that opens with `cd <folder> &&` does its work."""
    folder = _first_cd(command, cwd)
    return os.path.join(cwd, os.path.expanduser(folder)) if folder else cwd


def covers(name: str, rel: str) -> bool:
    """Whether a name a command gives (a file or a folder) can stand for this file."""
    return rel == name or rel.startswith(name.rstrip("/") + "/")


class _Reader:
    def __init__(self, cwd: str, root: str) -> None:
        self.cwd, self.root = cwd or root, root
        self.scripts: dict[str, str] = {}   # files this command writes itself, and then may run

    def plain(self, word: str) -> str:
        return _plain(word, self.cwd, self.root)

    def outside(self, name: str) -> bool:
        """An absolute path that is certainly not in the repository, variables and all."""
        fixed = _UNREADABLE.split(name, maxsplit=1)[0]
        return (fixed.startswith("/") and ".." not in name and not self.root.startswith(fixed)
                and relative(fixed.rstrip("/") + "/x", self.cwd, self.root) is None)

    def code(self, text: str) -> int:
        """What Python text can do to files."""
        if _CODE_RUNS.search(text) or self._imports_local(text):
            return ANYTHING
        if not _CODE_WRITES.search(_CODE_READ_OPEN.sub("", text)):
            return READS
        return ANYTHING if _CODE_FINDS.search(text) or _ODD_PATH.search(text) else NAMED

    def _imports_local(self, text: str) -> bool:
        """Whether the code imports a module of this repository, which may do the writing."""
        for frm, plain, inline in _CODE_IMPORT.findall(text):
            for item in (frm or plain or inline).split(","):
                top = item.strip().split(" ")[0]
                if top.startswith("."):
                    return True
                top = top.split(".")[0]
                if not top or top in sys.stdlib_module_names:
                    continue
                for base in (self.cwd, self.root, os.path.join(self.root, "src")):
                    if os.path.isdir(os.path.join(base, top)) or os.path.isfile(os.path.join(base, top + ".py")):
                        return True
        return False

    def script(self, name: str) -> int:
        """A script on disk: it only reads, or it may write anything (its arguments are unknown)."""
        if not name.endswith(".py"):
            return ANYTHING
        try:
            with open(os.path.join(self.cwd, os.path.expanduser(_seen(name))), encoding="utf-8") as handle:
                text = handle.read(MAX_SCRIPT_CHARS + 1)
        except (OSError, ValueError):
            return ANYTHING
        return READS if len(text) <= MAX_SCRIPT_CHARS and self.code(text) == READS else ANYTHING

    def piece(self, piece: str, bodies: list[str]) -> tuple[int, set[str]]:
        """One simple command: what it can do, and the files it names for that."""
        words = _words(piece)
        if not words or words[0] in ("for", "case", "function", "select") or words[0].startswith("#"):
            return READS, set()
        program = words[0].strip("'\"").rsplit("/", 1)[-1]
        rest = [w for w in words[1:] if not re.match(r"\d*[<>]", w)]
        plain = [self.plain(w) for w in rest if not w.startswith("-")]
        if program == "xargs":
            level, _ = self.piece(" ".join(rest), bodies)
            return (ANYTHING if level else READS), set()   # which files, only its input knows
        if program == "tar":
            into = re.search(r"\s(?:-C|--directory)[ =]?['\"]?([^\s'\"]+)", piece)
            unpacks = re.search(r"\s-?-?(?!C)\w*x", piece)
            return (ANYTHING if unpacks and not (into and self.outside(into[1])) else READS), set()
        if program in ("bash", "sh", "node") and rest[:1] in (["-n"], ["--check"]):
            return READS, set()
        if program in ("bash", "sh", "zsh", "dash") and len(rest) > 1 and re.fullmatch(r"-[a-z]*c", rest[0]):
            inner = rest[1][1:-1] if rest[1][:1] in ("'", '"') else rest[1]
            seen = reach(inner.replace('\\"', '"') if rest[1][:1] == '"' else inner, self.cwd, self.root)
            return seen.level, {os.path.join(self.root, n).translate(_HIDE) for n in seen.names | seen.hints}
        if program == "find":
            return (ANYTHING if re.search(r"-delete|-exec|-ok|-fprint|-fls", piece) else READS), set()
        if program in ("curl", "sort") and (to := _OUTPUT.search(piece)):
            name = self.plain(to[1])
            return (READS, set()) if self.outside(name) else (ANYTHING if _UNREADABLE.search(name) else NAMED, {name})
        if program in READERS:
            return (ANYTHING if re.search(READER_WRITES.get(program, r"(?!)"), piece) else READS), set()
        if program == "git":
            return self._git(plain, piece)
        if program == "ruff":
            fixes = plain[:1] == ["format"] and "--check" not in rest or "--fix" in rest
            return (ANYTHING, set(plain[1:])) if fixes else (READS, set())
        if program in ("cargo", "go") and plain[:1] and plain[0] in ("test", "build", "check", "vet", "clippy") \
                and "--fix" not in rest:
            return READS, set()
        if program in ("sed", "gsed", "perl") and not any(
                re.fullmatch(r"-\w*i\S*|--in-place\S*", w) for w in rest):
            return READS, set()
        if program in WRITERS:
            if program in ("patch", "rsync", "dd"):
                return ANYTHING, set()
            if program in ("sed", "gsed", "perl"):
                if not (plain := self._edited(rest)):
                    return ANYTHING, set()
                if any(re.match(r"-\w*?i.|--in-place=", w) and not re.fullmatch(r"-\w*i", w) for w in rest):
                    return ANYTHING, set(plain)   # and a backup beside each of them
            if program in ("cp", "mv", "ln", "install") and any(re.match(r"-\w*t|--target-dir", w) for w in rest):
                return ANYTHING, set()
            if any(_UNREADABLE.search(w) and not self.outside(w)
                   for w in (plain[-1:] if program in LAST_ARGUMENT else plain)):
                return ANYTHING, set()
            return NAMED, self._written(program, plain)
        if re.fullmatch(r"python[\d.]*", program):
            return self._python(piece, rest, bodies)
        return ANYTHING, set()

    def _edited(self, rest: list[str]) -> list[str]:
        """The files `sed -i` and `perl -i` change: not their script, which may hold anything."""
        files, given, skip = [], False, False
        for word in rest:
            if skip:
                skip = False
            elif re.fullmatch(r"-(?!M|\w*i)\w*[ef]|--expression|--file", word):
                given = skip = True
            elif word.startswith("-"):
                given = given or bool(re.match(r"-e.|--(?:expression|file)=", word))
            elif name := self.plain(word):
                files.append(name)
        return files if given else files[1:]

    def _written(self, program: str, plain: list[str]) -> set[str]:
        """The files a writer's arguments name. Copying or moving into a folder writes that one
        file in it, not everything the folder holds."""
        if program == "ln" and len(plain) == 1:
            return {os.path.basename(plain[0].rstrip("/"))}
        if program not in ("cp", "ln", "install", "mv") or len(plain) < 2:
            return set(plain[-1:] if program in LAST_ARGUMENT else plain)
        *sources, target = plain
        if os.path.isdir(os.path.join(self.cwd, os.path.expanduser(_seen(target)))):
            into = {os.path.join(target, os.path.basename(s.rstrip("/"))) for s in sources}
        else:
            into = {target}
        return into | (set(sources) if program == "mv" else set())

    def _git(self, plain: list[str], piece: str) -> tuple[int, set[str]]:
        if there := re.search(rf"\sgit\s+-C\s+({_NAME})", " " + piece):
            inner = self.plain(there[1])
            folder = os.path.join(self.cwd, os.path.expanduser(inner))
            if "$" not in folder and relative(folder + "/x", self.cwd, self.root) is None:
                return READS, set()   # another repository
            plain = [*plain[1:2], *(os.path.join(inner, n) for n in plain[2:])]
        verb, names = (plain[0], plain[1:]) if plain else ("", [])
        if verb in GIT_READERS or not verb or (verb == "stash" and names[:1] in (["list"], ["show"], ["drop"])):
            return READS, set()
        if verb in ("mv", "rm") or (verb in ("restore", "checkout") and " -- " in piece):
            return (ANYTHING if any(_UNREADABLE.search(n) for n in names) else NAMED), set(names)
        return ANYTHING, set()

    def _python(self, piece: str, rest: list[str], bodies: list[str]) -> tuple[int, set[str]]:
        kept, skip = [], False
        for word in rest:
            if skip or word in ("-W", "-X"):
                skip = not skip
                continue
            kept.append(word)
        if "-c" in kept:
            return self.code(piece.split("-c", 1)[1].strip().strip("'\"")), set()
        if "-m" in kept:
            module = (kept[kept.index("-m") + 1:] or [""])[0]
            return (READS if module in READER_MODULES else ANYTHING), set()
        plain = [self.plain(w) for w in kept if not w.startswith("-")]
        if plain and plain[0] in self.scripts:   # what is on disk now is not what will run
            return self.code(self.scripts[plain[0]]), set()
        if plain:
            return self.script(plain[0]), set()
        return max((self.code(b) for b in bodies), default=ANYTHING), set()


def _words(piece: str) -> list[str]:
    """The program and its arguments, without what merely runs it (`timeout 60 uv run python`)."""
    words = [w.lstrip("(").rstrip(")") if w.endswith(")") and "(" not in w.lstrip("(") else w.lstrip("(")
             for w in _WORD.findall(piece)]
    if words and re.match(r"\w+=[\"']?\$\(", words[0]) and words[0].count("(") > words[0].count(")"):
        words[0] = words[0].split("$(", 1)[1]   # `x=$(grep -c y z)`: the program is grep
    while words and (words[0] in KEYWORDS or not words[0].strip("'\"") or _SKIP_WORD.fullmatch(words[0])):
        if words.pop(0) in TAKES_VALUE and words:
            words.pop(0)
    return words


def _substitutions(shell: str) -> Iterator[str]:
    """The commands inside `$(...)` and backticks, nested ones too. Single quotes keep them from running."""
    live = _SINGLE_QUOTED.sub(lambda m: m["keep"] or "''", shell)
    yield from (m[1] for m in re.finditer(r"(?<!\\)`((?:\\.|[^`\\])*)`", live))
    for start in re.finditer(r"(?<!\\)\$\((?!\()", live):
        depth, end = 1, start.end()
        while end < len(live) and depth:
            depth += {"(": 1, ")": -1}.get(live[end], 0)
            end += 1
        yield live[start.end():end if depth else end - 1]


def reach(command: str, cwd: str, root: str) -> Reach:
    """What `command`, run in `cwd`, can do to the repository at `root`."""
    leading = bool(_first_cd(command, cwd or root))
    cwd = start_dir(command, cwd or root)
    reader = _Reader(cwd, root)
    text = command
    for spelling in sorted({root, os.path.realpath(root)}, key=len, reverse=True):
        text = text.replace(spelling + "/", _ROOT + "/")
    for name, bare, _, quoted in _ASSIGN.findall(text):
        value = bare or quoted
        text = re.sub(rf"\$(?:{name}\b|\{{{name}\}})", lambda _m, v=value: v, text)

    found: set[str] = set()

    def set_aside(m: re.Match[str]) -> str:
        """Take a file the command writes itself out of the text, keeping what it says."""
        quote = m.string[m.start(2) - 1]
        name = reader.plain(quote + m[2] + quote if quote in "'\"" else m[2])
        reader.scripts[name] = (reader.scripts.get(name, "") + "\n" if m[1] == ">>" else "") + m[6]
        (found if m[1] or m[0].startswith("tee") else set()).add(name)
        live = "" if m[3] else " ".join(f"$({c})" for c in islice(_substitutions(m[6]), MAX_INSIDE + 1))
        return f"{m[5]}\n{live}\n"

    text = _WRITTEN.sub(set_aside, text)
    documents = list(_HEREDOC.finditer(text))
    bodies = [m[4] for m in documents]
    shell = _COMMENT.sub(lambda m: m["keep"] or "", _HEREDOC.sub(lambda m: m[3] + "\n", text))
    unquoted = [m[4].replace("'", "") for m in documents if not m[1]]   # these run what they substitute
    inside = list(islice(_substitutions("\n".join([shell, *unquoted])), MAX_INSIDE + 1))
    if endless := len(inside) > MAX_INSIDE:
        inside = []
    redirects = [reader.plain(m["to"]) for part in (shell, *inside) for m in _REDIRECT.finditer(part) if m["to"]]
    aside = list(found)
    for target in redirects:
        reader.scripts.setdefault(target, "exec()")   # rewritten in a way this cannot read, before it may run
    found.update(redirects)
    pieces = [p for part in (shell, *inside) for p in _PIECE.findall(
        _INPUT.sub(lambda m: m["keep"] or " ", _REDIRECT.sub(lambda m: m["keep"] or " ", part)))]
    # Where a redirect goes cannot be read when it hangs on a variable set elsewhere, and nothing
    # can be read for certain when a quote has no partner.
    level = ANYTHING if endless or any(_UNREADABLE.search(t) and not reader.outside(t.replace(_ROOT, root)) for t in (*aside, *redirects)) \
        or re.search(r"['\"]", re.sub(_QUOTED, "", shell, flags=re.DOTALL)) else READS
    for piece in pieces:
        kind, names = reader.piece(piece.replace(_ROOT, root), bodies)
        found |= {n.replace(root + "/", _ROOT + "/") for n in names}
        level = max(level, kind)

    def resolve(name: str) -> str | None:
        if not name or _UNREADABLE.search(name):
            return None
        return relative(name.replace(_ROOT, root), root if name.startswith(_ROOT) else cwd, root)

    if any(resolve(n) for n in found):
        level = max(level, NAMED)
    hints: set[str] = set()
    ran = [text for path, text in reader.scripts.items() if sum(path in p for p in pieces)]
    code = "\n".join([*bodies, *(p for p in pieces if " -c " in p), *ran])
    if _CODE_WRITES.search(_CODE_READ_OPEN.sub("", code)) or re.search(r"\bexec\(\s*open", code):
        # Which of the paths in the text it writes cannot be known, so all of them count.
        named = {q: rel for q in _PATH_IN_CODE.findall(code) if (rel := resolve(q))}
        folders = {q for q, rel in named.items() if os.path.isdir(os.path.join(root, rel))}
        files = {q for q in named if q not in folders
                 and (Path(q).suffix or "/" in q or os.path.isfile(os.path.join(root, named[q])))}
        if level == NAMED and not files and not any(q.startswith("/") for q in _PATH_IN_CODE.findall(code)):
            level = ANYTHING   # it writes and names no file: the path is put together while it runs
        found |= files
        hints = {named[q] for q in folders}
    names = {rel for n in found if (rel := resolve(n))}
    # After a second change of folder, a relative name is not where it seems to be.
    moves = sum(_words(p)[:1] in (["cd"], ["pushd"], ["popd"]) for p in pieces)
    if moves > leading and any(not n.startswith((_ROOT, "/", "~")) for n in found):
        level = ANYTHING
    here = relative(os.path.join(cwd or root, "x"), root, root) is not None
    return Reach(level, names, hints, whole_tree=here and bool(_WHOLE_TREE.search(shell)),
                 restores=bool(_UNSTASH.fullmatch(command)))
