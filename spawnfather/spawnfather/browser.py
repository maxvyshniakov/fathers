"""agent-browser's session leftovers and its detached daemons (fathers#115).

agent-browser keeps one set of files per session in `~/.agent-browser` (`$SPAWNFATHER_AGENT_BROWSER` moves it):
`NAME.config`, `.target`, `.engine` and, while its daemon runs, `.pid` (the daemon's pid), `.sock`, `.stream` and
`.version`. A session's NAME often ends in the pid of the process that started it (`menu-dismissal-10752`). Nothing
ever removes them. Its subdirectories (downloaded browsers, saved auth and sessions, screenshots) and dotfiles are
not session files and are never touched.

Leftovers (part A): the sweep removes a session's files when its daemon runs no more (no process holds the pid its
`.pid` names as an agent-browser program, and no daemon holds its socket), the pid its name carries runs no more,
and none of its files changed for a day. When the process table cannot be read nothing is removed; when a daemon's
session cannot be told (no `.pid` names it and its sockets cannot be listed) nothing is removed either.

Daemons (part B): an agent-browser daemon detaches and launchd adopts it. It is matched to its session by the
`.pid` file that names it, else by the session socket it holds (lsof), and so to the process that started the
session (the pid in the session's name, started no later than the daemon). A daemon whose starting process belongs
to a spawnfather entry joins that entry (`daemons`) and is reaped with it; one whose starting process is in a
Slotfather lease's tree is that lease's in the CPU report (cpu.py), and spawnfather never stops anything for a lease.
A daemon no entry or lease owns, idle (under 1% CPU, its session unchanged) for an hour, is reported, never stopped.
"""
from __future__ import annotations

import io
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from . import cpu as _cpu
from . import defaults as _defaults
from . import entry as _entry
from . import events as _events
from . import owner as _owner
from . import procs as _procs
from . import safety as _safety
from . import settings as _settings
from .defaults import BROWSER_DAEMON_IDLE, BROWSER_IDLE_CPU, BROWSER_LEFTOVER_AGE, BROWSER_SETTLE, KNOWN_EVERY
from .entry import Entry
from .state import Store, as_dict, as_list

SUFFIXES = (".config", ".target", ".engine", ".pid", ".sock", ".stream", ".version")
STARTER = re.compile(r"-(\d+)\Z")
SHOWN = 50  # session names a report lists


def directory() -> Path:
    configured = os.environ.get("SPAWNFATHER_AGENT_BROWSER") or os.environ.get("JUNKFATHER_AGENT_BROWSER")
    return Path(configured or Path.home() / ".agent-browser").expanduser()


class Session(NamedTuple):
    name: str
    files: List[Path]
    newest: float  # the latest change of any of its files
    size: int  # bytes
    daemon: Optional[int]  # the pid its .pid file names

    @property
    def starter(self) -> Optional[int]:
        found = STARTER.search(self.name)
        return int(found[1]) if found and int(found[1]) > 1 else None  # pid 1 is launchd, never a starter

    @property
    def socket(self) -> str:
        return str(next((f for f in self.files if f.suffix == ".sock"), self.files[0].with_suffix(".sock")))


_CACHE: Dict[str, Any] = {}


def sessions(where: Path) -> Dict[str, Session]:
    """The session files at the top of `where`, by session name, read again only when the folder changed (a file
    added or removed changes its mtime; the supervisor asks every 15 s); {} when it does not exist."""
    try:
        stamp = os.stat(where).st_mtime_ns
    except OSError:
        return {}
    cached = _CACHE.get(str(where))
    if cached is not None and cached[0] == stamp and time.time() - cached[2] < 60:
        return dict(cached[1])
    found = read_sessions(where)
    _CACHE[str(where)] = (stamp, found, time.time())
    return dict(found)


def read_sessions(where: Path) -> Dict[str, Session]:
    """The session files at the top of `where`, by session name; {} when it does not exist. Regular files and
    sockets only, never a symbolic link, a directory or a dotfile."""
    grouped: Dict[str, List[Path]] = {}
    sizes: Dict[str, int] = {}
    newest: Dict[str, float] = {}
    try:
        listing = list(os.scandir(where))
    except OSError:
        return {}
    for item in listing:
        name, suffix = os.path.splitext(item.name)
        if item.name.startswith(".") or suffix not in SUFFIXES or not name:
            continue
        try:
            info = item.stat(follow_symlinks=False)
        except OSError:
            continue
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISSOCK(info.st_mode)):
            continue
        grouped.setdefault(name, []).append(Path(item.path))
        sizes[name] = sizes.get(name, 0) + info.st_size
        newest[name] = max(newest.get(name, 0.0), info.st_mtime)
    found: Dict[str, Session] = {}
    for name, files in grouped.items():
        daemon = None
        pid_file = next((f for f in files if f.suffix == ".pid"), None)
        if pid_file is not None:
            try:
                text = pid_file.read_text().strip()
                daemon = int(text) if text.isdigit() else None
            except OSError:
                pass
        found[name] = Session(name, sorted(files), newest[name], sizes[name], daemon)
    return found


def is_browser(proc: _procs.Proc) -> bool:
    """An agent-browser program (its daemon, `agent-browser-darwin-arm64`, or its command line client)."""
    return proc.program.startswith("agent-browser")


def sockets(pids: Sequence[int]) -> Optional[Dict[int, List[str]]]:
    """pid -> the Unix socket paths it holds (one lsof call); None when lsof cannot be asked."""
    if not pids:
        return {}
    try:
        text = _procs.run(["lsof", "-nP", "-a", "-p", ",".join(map(str, pids)), "-U", "-Fpn"], ok=(0, 1))
    except _procs.ProcError:
        return None
    found: Dict[int, List[str]] = {}
    pid = None
    for line in text.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
            found.setdefault(pid, [])
        elif line.startswith("n/") and pid is not None:
            found[pid].append(line[1:])
    return found


class Daemon(NamedTuple):
    proc: _procs.Proc
    session: Optional[Session]
    how: str  # "pid file", "socket", or "" when unmatched

    @property
    def starter(self) -> Optional[int]:
        return self.session.starter if self.session is not None else None


class Survey:
    """One look at the session directory and the daemons in a process table."""

    def __init__(self, table: _procs.Table, where: Optional[Path] = None,
                 socket_reader: Optional[Callable[[Sequence[int]], Optional[Dict[int, List[str]]]]] = None,
                 uid: Optional[int] = None, cached: bool = False):
        """`cached`: the folder as last read while unchanged (the supervisor's and a reap's look for daemons);
        the sweep reads it afresh."""
        self.table = table
        self.where = where or directory()
        self.sessions = sessions(self.where) if cached else read_sessions(self.where)
        uid = os.getuid() if uid is None else uid
        named = {s.daemon: s for s in self.sessions.values() if s.daemon is not None}
        candidates = [p for p in table.procs.values() if p.uid == uid and is_browser(p)
                      and (p.pid in named or p.ppid == 1)]
        self.daemons: List[Daemon] = []
        self.unresolved = False  # a daemon whose session could not be told
        unmatched: List[_procs.Proc] = []
        for proc in candidates:
            session = named.get(proc.pid)
            if session is not None:
                self.daemons.append(Daemon(proc, session, "pid file"))
            else:
                unmatched.append(proc)
        if unmatched and self.sessions:
            held = (socket_reader or sockets)([p.pid for p in unmatched])
            by_socket = {s.socket: s for s in self.sessions.values()}
            for proc in unmatched:
                session = None
                if held is None:
                    self.unresolved = True
                else:
                    session = next((by_socket[path] for path in held.get(proc.pid, []) if path in by_socket), None)
                self.daemons.append(Daemon(proc, session, "socket" if session else ""))
        else:
            self.daemons += [Daemon(p, None, "") for p in unmatched]

    def starter_of(self, daemon: Daemon) -> Optional[_procs.Proc]:
        """The process that started the daemon's session, while it runs: the pid in the session's name, started no
        later than the daemon (a later process has taken the pid)."""
        found = self.table.get(daemon.starter)
        if found is None or found.started is None or daemon.proc.started is None:
            return None
        return found if found.started <= daemon.proc.started else None

    def held_sessions(self) -> Set[str]:
        return {d.session.name for d in self.daemons if d.session is not None}

    # Part A

    def leftovers(self, now: float) -> List[Session]:
        """Sessions whose daemon and starting pid are gone and whose files are older than a day."""
        if self.unresolved:
            return []
        held = self.held_sessions()
        found: List[Session] = []
        for session in self.sessions.values():
            if session.name in held or now - session.newest < BROWSER_LEFTOVER_AGE:
                continue
            daemon = self.table.get(session.daemon)
            if daemon is not None and is_browser(daemon):
                continue
            if session.starter is not None and session.starter in self.table.procs:
                continue
            found.append(session)
        return sorted(found, key=lambda s: s.name)

    # Part B

    def daemons_below(self, members: Iterable[_procs.Proc]) -> List[_procs.Proc]:
        """The daemons whose starting process is one of `members` (an entry's processes)."""
        pids = {p.pid for p in members}
        found: List[_procs.Proc] = []
        for daemon in self.daemons:
            starter = self.starter_of(daemon)
            if starter is not None and starter.pid in pids and daemon.proc.pid not in pids:
                found.append(daemon.proc)
        return found

    def rule(self, leases: _cpu.Rule) -> _cpu.Rule:
        """The CPU report's daemon step: a daemon whose starting process a lease claims is that lease's."""
        claims: Dict[int, _cpu.Owner] = {}
        for daemon in self.daemons:
            starter = self.starter_of(daemon)
            if starter is None:
                continue
            owner = _cpu.owner_of(starter.pid, self.table, [leases])
            if owner is not None:
                claims[daemon.proc.pid] = {**owner, "via": f"agent-browser daemon {daemon.proc.pid}"}
        return _cpu.Rule("lease", claims)

    def idle(self, owned: Set[int], leases: _cpu.Rule, now: float) -> List[Dict[str, Any]]:
        """Daemons no entry or lease owns, idle for an hour: what the sweep reports."""
        found: List[Dict[str, Any]] = []
        for daemon in self.daemons:
            proc = daemon.proc
            if proc.pid in owned:
                continue
            starter = self.starter_of(daemon)
            if starter is not None and _cpu.owner_of(starter.pid, self.table, [leases]) is not None:
                continue
            tree = [proc, *self.table.descendants(proc.pid)]
            busy = sum(p.cpu for p in tree)
            age = self.table.age(proc)
            changed = now - daemon.session.newest if daemon.session is not None else age
            if busy >= BROWSER_IDLE_CPU or age is None or age < BROWSER_DAEMON_IDLE \
                    or changed is None or changed < BROWSER_DAEMON_IDLE:
                continue
            found.append({"pid": proc.pid, "start": proc.start, "cmd": proc.cmd[:_cpu.CMD_MAX],
                          "session": daemon.session.name if daemon.session else None, "matched": daemon.how or None,
                          "starter": daemon.starter, "age": age, "idle": changed, "cpu": round(busy, 1),
                          "processes": len(tree)})
        return found


def still_leftover(session: Session, table: Optional[_procs.Table], now: float) -> Optional[str]:
    """Read again right before its files go: why the session is no longer a leftover, or None. Any of its files
    (any suffix) changed within the day, its `.pid` now names a running agent-browser program, or its starting pid
    runs again: a daemon that started during the sweep keeps its socket and pid file."""
    if table is None:
        return "the process table cannot be read"
    base = session.files[0].with_suffix("")
    for suffix in SUFFIXES:
        path = Path(f"{base}{suffix}")
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            return f"{path.name}: {error.strerror or error}"
        if now - info.st_mtime < BROWSER_LEFTOVER_AGE:
            return f"{path.name} changed within the day"
        if suffix == ".pid":
            try:
                text = path.read_text().strip()
            except OSError:
                return f"{path.name} cannot be read"
            daemon = table.get(int(text)) if text.isdigit() else None
            if daemon is not None and is_browser(daemon):
                return f"its daemon {daemon.pid} runs"
    if session.starter is not None and session.starter in table.procs:
        return f"its starting pid {session.starter} runs"
    return None


def clean(survey: Survey, now: float, dry_run: bool,
          reader: Optional[Callable[[], Optional[_procs.Table]]] = None) -> Dict[str, Any]:
    """Remove (or, in a dry run, list) the leftover sessions' files. The process table is read again before the
    removals start, and each session is checked again right before its files go (still_leftover). Returns the
    report part."""
    found = survey.leftovers(now)
    report: Dict[str, Any] = {"dir": str(survey.where), "sessions": len(survey.sessions), "removed": 0,
                              "files": 0, "bytes": 0, "names": [], "notes": []}
    if survey.unresolved:
        report["notes"].append("an agent-browser daemon's session cannot be told (lsof failed): nothing removed")
    table = (reader or _procs.read_or_none)() if found else None  # looked up now: a test can stand in for it
    for session in found:
        why = still_leftover(session, table, now)
        if why:
            report["notes"].append(f"{session.name} kept: {why}")
            continue
        removed = 0
        for path in session.files:
            try:
                info = path.lstat()
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISSOCK(info.st_mode)) \
                        or now - info.st_mtime < BROWSER_LEFTOVER_AGE:
                    continue
                if not dry_run:
                    path.unlink()
                removed += 1
                report["bytes"] += info.st_size
            except OSError as error:
                report["notes"].append(f"{path.name}: {error.strerror or error}")
        if removed:
            report["removed"] += 1
            report["files"] += removed
            if len(report["names"]) < SHOWN:
                report["names"].append(session.name)
    return report


def text(report: Mapping[str, Any], dry_run: bool) -> List[str]:
    """The browser part of the sweep's text."""
    leftovers = as_dict(report.get("leftovers"))
    names = [str(name) for name in as_list(leftovers.get("names"))]
    removed = int(leftovers.get("removed") or 0)
    lines: List[str] = []
    if removed:
        verb = "would remove" if dry_run else "removed"
        more = removed - len(names)
        lines.append(f"agent-browser: {verb} {removed} leftover session(s), {leftovers.get('files')} files, "
                     f"{leftovers.get('bytes')} bytes: {', '.join(names)}" + (f" and {more} more" if more > 0 else ""))
    for item in map(as_dict, as_list(report.get("idle"))):
        lines.append(f"idle agent-browser daemon pid {item.get('pid')} (session {item.get('session') or '?'}, idle "
                     f"{float(item.get('idle') or 0) / 3600:.1f} h), no entry or lease owns it: {item.get('cmd')}")
    lines += [f"agent-browser note: {note}" for note in as_list(leftovers.get("notes"))]
    return lines


# Foreground agent-browser daemon ownership (fathers#276)

_OPERATORS = "();<>|&\n"
_SEPARATORS = frozenset({";", ";;", "\n", "&&", "||", "|", "&", "(", ")"})
_MULTI_OPS = ("&>>", "&&", "||", ";;", "<<", ">>", "<&", ">&", "<>", ">|", "&>")
_ASSIGNMENT = re.compile(r"\A([A-Za-z_][A-Za-z0-9_]*)=(.*)\Z", re.DOTALL)
_SHELLS = frozenset({"sh", "bash", "zsh"})
_META_SUBCOMMANDS = frozenset({"skills", "install", "upgrade", "doctor", "profiles", "plugin", "session"})
_HELP_FLAGS = frozenset({"-h", "--help", "-V", "--version"})
_VALUE_FLAGS = frozenset({
    "--session", "--session-name", "--namespace", "--cdp", "--profile", "--proxy", "--proxy-bypass", "--user-agent",
    "--headers", "--args", "--state", "--config", "--color-scheme", "--viewport", "--timeout", "--provider",
    "--executable-path", "--extension", "--init-script", "--enable", "--ca-cert", "--download-path",
    "--allowed-domains", "--action-policy", "--confirm-actions", "--max-output", "--engine", "--device",
    "--idle-timeout", "--input-mode", "--model", "--depth", "--selector", "--restore-save", "--restore-check-url",
    "--restore-check-text", "--restore-check-fn", "--screenshot-dir", "--screenshot-quality", "--screenshot-format",
    "--hide-scrollbars", "-p", "-s", "-t", "-d",
})
_MAX_PARSE_DEPTH = 5


class BrowserCall(NamedTuple):
    session: str
    action: str  # "use" | "close"


class _CommentPreservingStream(io.StringIO):
    """StringIO whose readline() stops before '\\n' so shlex comments keep '\\n' as a command separator."""

    def readline(self, size: Optional[int] = -1) -> str:
        line = super().readline() if size is None else super().readline(size)
        if line.endswith("\n"):
            self.seek(self.tell() - 1)
            return line[:-1]
        return line


def _is_redirection(token: str) -> bool:
    return token == ">|" or (bool(token) and ("<" in token or ">" in token) and all(ch in "<>&" for ch in token))


def _expand_operator_token(token: str) -> List[str]:
    """Split contiguous shlex punctuation runs (e.g. '\\n\\n', ';\\n', '&&\\n', ');') into individual operators."""
    if not token or not all(ch in _OPERATORS for ch in token):
        return [token]
    parts: List[str] = []
    idx = 0
    while idx < len(token):
        for op in _MULTI_OPS:
            if token.startswith(op, idx):
                parts.append(op)
                idx += len(op)
                break
        else:
            parts.append(token[idx])
            idx += 1
    return parts


def _split_simple_commands(command: str) -> List[List[str]]:
    """Split a shell string into simple-command word lists, stripping redirections and operators."""
    lexer = shlex.shlex(_CommentPreservingStream(command), posix=True, punctuation_chars=_OPERATORS)
    lexer.whitespace, lexer.whitespace_split = " \t\r", True
    try:
        raw_tokens = list(lexer)
    except ValueError:
        return []
    tokens: List[str] = []
    for raw in raw_tokens:
        tokens.extend(_expand_operator_token(raw))
    commands: List[List[str]] = []
    current: List[str] = []
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if token in _SEPARATORS:
            if current:
                commands.append(current)
                current = []
            idx += 1
            continue
        if _is_redirection(token):
            if current and current[-1].isdigit():
                current.pop()
            idx += 1
            if idx < len(tokens) and tokens[idx] not in _SEPARATORS:
                idx += 1
            continue
        current.append(token)
        idx += 1
    if current:
        commands.append(current)
    return commands


def _valid_session_name(name: str) -> bool:
    return bool(name) and not name.startswith((".", "-")) and bool(_owner.SAFE_NAME.match(name))


def _parse_agent_browser_args(args: Sequence[str], effective_vars: Mapping[str, str]) -> Optional[BrowserCall]:
    explicit_session: Optional[str] = None
    subcommand: Optional[str] = None
    saw_double_dash = False
    idx = 0
    while idx < len(args):
        token = args[idx]
        if not saw_double_dash:
            if token == "--":
                saw_double_dash = True
                idx += 1
                continue
            if token in _HELP_FLAGS:
                return None
            if token == "--session":
                if idx + 1 >= len(args):
                    return None
                explicit_session = args[idx + 1]
                idx += 2
                continue
            if token.startswith("--session="):
                explicit_session = token.split("=", 1)[1]
                idx += 1
                continue
            if token in _VALUE_FLAGS:
                idx += 2
                continue
            if token.startswith("-"):
                idx += 1
                continue
            if subcommand is None:
                subcommand = token
        elif subcommand is None:
            subcommand = token
        idx += 1
    if subcommand is None or subcommand in _META_SUBCOMMANDS:
        return None
    session_name = explicit_session if explicit_session is not None else (
        effective_vars.get("AGENT_BROWSER_SESSION") or "default"
    )
    if not _valid_session_name(session_name):
        return None
    return BrowserCall(session_name, "close" if subcommand == "close" else "use")


def _parse_simple_command(words: List[str], shell_vars: Dict[str, str], depth: int) -> List[BrowserCall]:
    idx = 0
    inline_vars: Dict[str, str] = {}
    while idx < len(words):
        matched = _ASSIGNMENT.match(words[idx])
        if not matched:
            break
        inline_vars[matched[1]] = matched[2]
        idx += 1
    if idx >= len(words):
        shell_vars.update(inline_vars)
        return []
    if words[idx] == "export":
        for word in words[idx + 1:]:
            if word == "--" or word.startswith("-"):
                continue
            matched = _ASSIGNMENT.match(word)
            if matched:
                shell_vars[matched[1]] = matched[2]
        return []

    effective_vars = {**shell_vars, **inline_vars}
    via_pkg_runner = False

    while idx < len(words):
        prog = os.path.basename(words[idx])
        if prog == "env":
            idx += 1
            while idx < len(words):
                tok = words[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-i", "--ignore-environment", "-"):
                    effective_vars.clear()
                    idx += 1
                    continue
                if tok in ("-u", "--unset"):
                    if idx + 1 < len(words):
                        effective_vars.pop(words[idx + 1], None)
                    idx += 2
                    continue
                if tok.startswith("--unset="):
                    effective_vars.pop(tok.split("=", 1)[1], None)
                    idx += 1
                    continue
                if tok.startswith("-u") and len(tok) > 2:
                    effective_vars.pop(tok[2:], None)
                    idx += 1
                    continue
                if tok in ("-C", "-S"):
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                matched = _ASSIGNMENT.match(tok)
                if matched:
                    effective_vars[matched[1]] = matched[2]
                    idx += 1
                    continue
                break
            continue
        if prog == "command":
            idx += 1
            while idx < len(words) and words[idx].startswith("-"):
                tok = words[idx]
                idx += 1
                if tok == "--":
                    break
                if "v" in tok[1:] or "V" in tok[1:]:
                    return []
            continue
        if prog in ("nohup", "time"):
            idx += 1
            while idx < len(words) and words[idx].startswith("-"):
                tok = words[idx]
                idx += 1
                if tok == "--":
                    break
            continue
        if prog == "exec":
            idx += 1
            while idx < len(words) and words[idx].startswith("-"):
                tok = words[idx]
                idx += 1
                if tok == "--":
                    break
                if tok == "-a":
                    idx += 1
            continue
        if prog == "timeout":
            idx += 1
            while idx < len(words) and words[idx].startswith("-"):
                tok = words[idx]
                idx += 1
                if tok == "--":
                    break
                if tok in ("-s", "-k", "--signal", "--kill-after"):
                    idx += 1
            if idx < len(words):
                idx += 1  # duration positional argument
            continue
        if prog in ("npx", "bunx"):
            idx += 1
            via_pkg_runner = True
            while idx < len(words) and words[idx].startswith("-"):
                tok = words[idx]
                idx += 1
                if tok == "--":
                    break
                if tok in ("-p", "--package"):
                    idx += 1
            continue
        if prog in _SHELLS and depth < _MAX_PARSE_DEPTH:
            scan = idx + 1
            script: Optional[str] = None
            while scan < len(words):
                tok = words[scan]
                if tok in ("--", "-"):
                    break
                if tok in ("-o", "+o"):
                    scan += 2
                    continue
                if tok.startswith("--"):
                    scan += 1
                    continue
                if tok.startswith("-") and "c" in tok[1:]:
                    if scan + 1 < len(words):
                        script = words[scan + 1]
                    break
                if tok.startswith("-") and tok.endswith("o"):
                    scan += 2
                    continue
                if tok.startswith(("-", "+")):
                    scan += 1
                    continue
                break
            if script is not None:
                return _parse_script(script, effective_vars, depth + 1)
            return []
        break

    if idx >= len(words):
        return []
    prog = os.path.basename(words[idx])
    is_target = (prog == "agent-browser" or prog.startswith("agent-browser@")) if via_pkg_runner else (
        prog == "agent-browser" or prog.startswith("agent-browser-")
    )
    if not is_target:
        return []
    call = _parse_agent_browser_args(words[idx + 1:], effective_vars)
    return [call] if call is not None else []


def _parse_script(command: str, initial_vars: Mapping[str, str], depth: int) -> List[BrowserCall]:
    if "agent-browser" not in command:
        return []
    shell_vars = dict(initial_vars)
    found: List[BrowserCall] = []
    for words in _split_simple_commands(command):
        found.extend(_parse_simple_command(words, shell_vars, depth))
    return found


def parse_invocations(command: str, env: Optional[Mapping[str, str]] = None) -> List[BrowserCall]:
    """Parse foreground `agent-browser` invocations in command position from a Bash command string."""
    if "agent-browser" not in command:
        return []
    from . import background as _background
    if _background.owns_itself(command):
        return []
    initial: Dict[str, str] = {}
    source = os.environ if env is None else env
    raw_session = source.get("AGENT_BROWSER_SESSION")
    if isinstance(raw_session, str) and raw_session:
        initial["AGENT_BROWSER_SESSION"] = raw_session
    return _parse_script(command, initial, 0)


def _active_browser_entries(store: Store, browser_dir: Path, session_name: str) -> List[Entry]:
    target_dir = str(browser_dir)
    return [
        entry for entry in store.entries()
        if (entry.get("state") in _entry.ACTIVE
            and entry.get("auto") == _entry.AUTO_BROWSER
            and entry.get("browser_session") == session_name
            and (entry.get("browser_dir") or str(directory())) == target_dir)
    ]


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _entry_is_live(entry: Entry, browser_dir: Path, session_name: str, table: Optional[_procs.Table]) -> bool:
    if entry.get("state") != _entry.RUNNING:
        return False
    pid = entry.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    pid_file = browser_dir / f"{session_name}.pid"
    try:
        text_pid = pid_file.read_text(encoding="utf-8").strip()
    except OSError:
        text_pid = ""
    if text_pid.isdigit() and int(text_pid) != pid:
        return False
    if table is not None:
        from . import reap as _reap
        return bool(_reap.members(entry, table)[0])
    return _pid_exists(pid)


def _owner_env(base_env: Mapping[str, str], session_id: str, table: Optional[_procs.Table]) -> Dict[str, str]:
    session_env = dict(base_env)
    codex_id = base_env.get("CODEX_THREAD_ID") or base_env.get("CODEX_SESSION_ID")
    claude_id = base_env.get("CLAUDE_CODE_SESSION_ID")
    is_codex = (codex_id == session_id) or (
        claude_id != session_id
        and table is not None
        and _owner.nearest(table, os.getpid(), _safety.codex) is not None
        and _owner.nearest(table, os.getpid(), _safety.claude) is None
    )
    if is_codex:
        session_env.pop("CLAUDE_CODE_SESSION_ID", None)
        session_env.pop("CLAUDE_PID", None)
        session_env["CODEX_THREAD_ID"] = session_id
    else:
        session_env.pop("CODEX_THREAD_ID", None)
        session_env.pop("CODEX_SESSION_ID", None)
        session_env["CLAUDE_CODE_SESSION_ID"] = session_id
    return session_env


def _command_from_hook(data: Mapping[str, Any]) -> Optional[str]:
    if data.get("tool_name") not in ("Bash", "shell", "local_shell", "exec_command"):
        return None
    command = as_dict(data.get("tool_input")).get("command")
    if isinstance(command, str):
        return command
    if isinstance(command, list):
        words: List[str] = []
        for word in as_list(command):
            if not isinstance(word, str):
                return None
            words.append(word)
        return shlex.join(words)
    return None


def observe_pre_tool_use(
    data: Mapping[str, Any],
    store: Store,
    env: Optional[Mapping[str, str]] = None,
    spawn: Optional[Callable[[List[str]], None]] = None,
    *,
    now: Optional[float] = None,
    where: Optional[Path] = None,
    reader: Optional[Callable[[], Optional[_procs.Table]]] = None,
    socket_reader: Optional[Callable[[Sequence[int]], Optional[Dict[int, List[str]]]]] = None,
) -> List[List[str]]:
    """Observe a `PreToolUse` Bash event for foreground `agent-browser` calls.

    Touches the idle TTL of already-owned live browser sessions; for unowned, restarting, or stale sessions with no
    pre-existing live daemon (unless restarting), detaches `spawnfather browser-watch` with a pre-call snapshot so the
    hook never blocks. Returns spawned argvs.
    """
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return []
    command = _command_from_hook(data)
    if command is None or "agent-browser" not in command:
        return []
    calls = parse_invocations(command, env)
    if not calls:
        return []

    active_sessions: List[str] = []
    restarting: Set[str] = set()
    saw_close: Set[str] = set()
    for call in calls:
        if call.action == "close":
            saw_close.add(call.session)
        elif call.action == "use":
            if call.session not in active_sessions:
                active_sessions.append(call.session)
            if call.session in saw_close:
                restarting.add(call.session)
    if not active_sessions:
        return []

    at = time.time() if now is None else now
    browser_dir = where or directory()
    table: Optional[_procs.Table] = None
    table_loaded = False

    def load_table() -> Optional[_procs.Table]:
        nonlocal table, table_loaded
        if not table_loaded:
            table = (reader or _procs.read_or_none)()
            table_loaded = True
        return table

    to_watch: List[str] = []
    for session_name in active_sessions:
        if session_name in restarting:
            to_watch.append(session_name)
            continue
        existing_entries = _active_browser_entries(store, browser_dir, session_name)
        check_table = load_table() if (existing_entries and reader is not None) else None
        live_entry = next(
            (e for e in existing_entries if _entry_is_live(e, browser_dir, session_name, check_table)),
            None,
        )
        if live_entry is not None:
            _entry.touch(store, live_entry["id"], now=at)
        else:
            to_watch.append(session_name)

    if not to_watch:
        return []

    table = load_table()
    if table is None:
        return []
    survey = Survey(table, browser_dir, socket_reader=socket_reader, cached=False)
    live_by_session = {d.session.name for d in survey.daemons if d.session is not None}
    pre_existing = sorted(d.proc.pid for d in survey.daemons)

    from . import hook as _hook
    from .launch import self_command

    agent_id = data.get("agent_id")
    agent_type = data.get("agent_type")
    cwd = data.get("cwd")
    cwd_str = cwd if isinstance(cwd, str) and cwd else "/"
    agent_str = agent_id if isinstance(agent_id, str) and agent_id else None
    base_env = os.environ if env is None else env
    who = _owner.resolve(_owner_env(base_env, session_id, table), table, cwd_str, store,
                         agent=agent_str, claims=False)

    spawned: List[List[str]] = []
    for session_name in to_watch:
        if session_name in live_by_session and session_name not in restarting:
            continue
        args = [
            "browser-watch",
            f"--session-name={session_name}",
            f"--browser-dir={browser_dir}",
            f"--owner-session={session_id}",
            f"--before={at:.3f}",
        ]
        if isinstance(who.get("kind"), str) and who["kind"]:
            args.append(f"--owner-kind={who['kind']}")
        if isinstance(who.get("pid"), int) and not isinstance(who.get("pid"), bool):
            args.append(f"--owner-pid={who['pid']}")
        if isinstance(who.get("pid_start"), str) and who["pid_start"]:
            args.append(f"--owner-pid-start={who['pid_start']}")
        if isinstance(who.get("lane"), str) and who["lane"]:
            args.append(f"--owner-lane={who['lane']}")
        if agent_str:
            args.append(f"--agent={agent_str}")
        if isinstance(agent_type, str) and agent_type:
            args.append(f"--agent-type={agent_type}")
        if isinstance(cwd, str) and cwd:
            args.append(f"--cwd={cwd}")
        if pre_existing:
            args.append(f"--pre-existing={','.join(map(str, pre_existing))}")
        argv = self_command(*args)
        (spawn or _hook.detached)(argv)
        spawned.append(argv)
    return spawned


def _find_new_daemon(
    table: _procs.Table,
    browser_dir: Path,
    session_name: str,
    before_epoch: float,
    pre_existing_pids: Set[int],
    uid: int,
    socket_reader: Optional[Callable[[Sequence[int]], Optional[Dict[int, List[str]]]]] = None,
) -> Optional[_procs.Proc]:
    survey = Survey(table, browser_dir, socket_reader=socket_reader, uid=uid, cached=False)
    min_started = int(before_epoch) - 1
    for daemon in survey.daemons:
        if daemon.session is None or daemon.session.name != session_name:
            continue
        proc = daemon.proc
        if proc.pid in pre_existing_pids or proc.uid != uid or not is_browser(proc):
            continue
        if proc.started is None or proc.started < min_started:
            continue
        return proc
    return None


def _daemon_already_held(store: Store, daemon_pid: int, table: _procs.Table) -> bool:
    from . import reap as _reap
    for other in store.entries():
        if other.get("state") not in _entry.ACTIVE or other.get("mode") == "resource":
            continue
        if other.get("pid") == daemon_pid:
            return True
        if any(len(item) >= 1 and item[0] == daemon_pid for item in other.get("daemons") or []):
            return True
        if daemon_pid in {p.pid for p in _reap.members(other, table)[0]}:
            return True
    return False


class BrowserDriver:
    """Supervision driver for an auto-owned foreground `agent-browser` daemon (`browser.watch_session`)."""

    max_wait = KNOWN_EVERY
    wait_first = True

    def __init__(self, entry_id: str, eyes: Any, reader: Callable[[], _procs.Table] = _procs.Table.read):
        self.entry_id = entry_id
        self.eyes = eyes
        self.reader = reader

    def notice(self, message: str) -> None:
        pass

    def holds_leader(self) -> bool:
        return False

    def check_interrupt(self, store: Store, entry_id: str) -> Optional[bool]:
        return None

    def wait(self, timeout: float) -> None:
        self.eyes.wait(timeout)

    def refresh(self, store: Store, entry: Entry, seen_at: float) -> Optional[bool]:
        from . import reap as _reap
        table = self.reader()
        running, _ = _reap.members(entry, table)
        if running:
            _entry.known(store, self.entry_id, running)
            return None
        updated = _entry.gone(store, self.entry_id, now=seen_at)
        if updated is not None:
            _events.write(store.root, "entry.gone", _events.subject(updated), _events.tool("supervisor"),
                          {"how": "gone"})
        return True

    def finish_external(self, store: Store, entry: Optional[Entry]) -> bool:
        return True

    def finish_ttl(self, store: Store, entry_id: str, result: Dict[str, Any]) -> bool:
        return True


def watch_session(
    store: Store,
    *,
    session_name: str,
    browser_dir: Path,
    owner_session: str,
    before_epoch: float,
    owner_kind: Optional[str] = None,
    owner_pid: Optional[int] = None,
    owner_pid_start: Optional[str] = None,
    owner_lane: Optional[str] = None,
    agent_id: Optional[str] = None,
    agent_type: Optional[str] = None,
    cwd: str = "/",
    pre_existing_pids: Optional[Set[int]] = None,
    env: Optional[Mapping[str, str]] = None,
    settle: float = BROWSER_SETTLE,
    poll_interval: float = 0.25,
    timer: Optional[Any] = None,
    reader: Optional[Callable[[], _procs.Table]] = None,
    socket_reader: Optional[Callable[[Sequence[int]], Optional[Dict[int, List[str]]]]] = None,
    eyes: Optional[Any] = None,
    reaper: Optional[Callable[..., Dict[str, Any]]] = None,
    uid: Optional[int] = None,
) -> int:
    """Wait for a foreground `agent-browser` daemon to appear for `session_name`, adopt it, and supervise it."""
    if not _valid_session_name(session_name) or not owner_session:
        return 0
    from . import background as _background
    from . import leftovers as _leftovers
    from . import reap as _reap
    from . import supervise as _supervise

    active_timer = timer or _supervise.Timer()
    read_table = reader or _procs.Table.read
    effective_uid = os.getuid() if uid is None else uid
    pre_pids = set(pre_existing_pids or ())

    def check() -> Optional[Tuple[_procs.Table, _procs.Proc]]:
        try:
            tbl = read_table()
        except _procs.ProcError:
            return None
        found_proc = _find_new_daemon(tbl, browser_dir, session_name, before_epoch, pre_pids, effective_uid,
                                      socket_reader=socket_reader)
        return (tbl, found_proc) if found_proc is not None else None

    discovered = active_timer.poll_until(check, settle, poll_interval)
    if discovered is None:
        return 0
    table, daemon = discovered

    base_env = os.environ if env is None else env
    session_env = _owner_env(base_env, owner_session, table)

    entry_id: Optional[str] = None
    adopted_entry: Optional[Entry] = None
    who: Dict[str, Any] = {}
    ttl = _settings.value("own.browser_ttl", store.root)

    with store.lock():
        live_existing = next(
            (e for e in _active_browser_entries(store, browser_dir, session_name)
             if e.get("state") == _entry.RUNNING and _reap.members(e, table)[0]),
            None,
        )
        if live_existing is not None:
            if not live_existing.get("no_ttl"):
                existing_ttl = float(live_existing.get("ttl") or ttl)
                if existing_ttl > 0:
                    live_existing["expires"] = max(
                        float(live_existing.get("expires") or 0),
                        active_timer.wall() + existing_ttl,
                    )
                    store.save(live_existing)
            return 0
        if _daemon_already_held(store, daemon.pid, table):
            return 0
        if _safety.adopt_refusal(daemon.pid, table, lambda _: False):
            return 0

        who = _owner.resolve(session_env, table, cwd or "/", store, agent=agent_id or None, claims=False)
        if owner_kind:
            who["kind"] = owner_kind
            who["session"] = owner_session
        if owner_pid is not None:
            who["pid"] = owner_pid
            who["pid_start"] = owner_pid_start
        if owner_lane is not None:
            who["lane"] = owner_lane
        who["agent_type"] = agent_type if who.get("agent") else None
        made = _entry.new(store, [daemon.cmd], ttl, "session", f"agent-browser {session_name}", who, "adopted",
                          cwd or "/", now=active_timer.wall())
        made["auto"] = _entry.AUTO_BROWSER
        made["browser_session"] = session_name
        made["browser_dir"] = str(browser_dir)
        made["daemons"] = [[daemon.pid, daemon.start, daemon.cmd]]
        me = table.get(os.getpid())
        made["supervisor"] = {"pid": os.getpid(), "start": me.start if me else None}

        theirs = _reap.claimed_elsewhere(store, made, table)
        raw_members = [daemon, *table.descendants(daemon.pid, prune=_safety.unsafe)]
        safe_members = [
            p for p in _safety.signallable(raw_members, table, uid=effective_uid)
            if p.pid != os.getpid() and (theirs.get(p.pid) or (0, False))[0] < _reap.DIRECT
        ]
        if daemon not in safe_members:
            safe_members = [daemon, *safe_members]
        made.update({
            "state": _entry.RUNNING,
            "pid": daemon.pid,
            "pgid": daemon.pgid,
            "start": daemon.start,
            "seen": daemon.cmd,
            "group": daemon.pgid == daemon.pid,
        })
        _entry.set_known(made, safe_members)
        store.save(made)
        entry_id = made["id"]
        adopted_entry = made

    assert entry_id is not None and adopted_entry is not None
    _events.write(
        store.root,
        "entry.adopted",
        _events.subject(adopted_entry),
        _events.actor_of(who),
        {
            "cmd": daemon.cmd,
            "ttl": ttl,
            "keep": "session",
            "pgid": daemon.pgid,
            "group": adopted_entry["group"],
            "auto": _entry.AUTO_BROWSER,
            "browser_session": session_name,
        },
    )

    ended_record = _leftovers.ended(store, owner_session)
    ended_at = ended_record.get("at") if isinstance(ended_record, dict) else None
    raced_end = (
        ended_record is not None
        and isinstance(ended_at, (int, float))
        and not isinstance(ended_at, bool)
        and float(ended_at) >= before_epoch - 0.001
    )
    if raced_end or _owner.alive(who, table) is False:
        reason = (
            f"session-end ({ended_record.get('reason') or '?'})"
            if raced_end and ended_record is not None
            else "owner gone"
        )
        (reaper or _reap.reap)(store, entry_id, reason, actor=_events.tool("supervisor"))
        return 0

    watcher_eyes = eyes or _background.Eyes(
        os.environ.get("SPAWNFATHER_WATCH") or os.environ.get("JUNKFATHER_WATCH") or ""
    )
    watcher_eyes.add(daemon.pid)
    driver = BrowserDriver(entry_id, watcher_eyes, reader=read_table)
    _supervise.run(
        store,
        entry_id,
        driver,
        timer=active_timer,
        reaper=reaper,
        reader=read_table,
    )
    return 0


def close_session(
    entry: Entry,
    table: _procs.Table,
    targets: Sequence[_procs.Proc],
    grace: float = _defaults.GRACE,
    runner: Optional[Callable[[List[str], float], Any]] = None,
) -> bool:
    """Gracefully close an owned foreground `agent-browser` session before signalling any remaining processes.

    Runs `[agent-browser, "--session", NAME, "close"]` only when `NAME.pid` positively names the recorded daemon PID
    and `procs.identities` confirms the daemon's `(start, cmd)` right before invoking `close` (never touching a session
    reused by a human). Returns True when `close` was invoked, False when skipped or `agent-browser` cannot be run.
    """
    session_name = entry.get("browser_session")
    if not isinstance(session_name, str) or not _valid_session_name(session_name):
        return False
    recorded_pid = entry.get("pid")
    if not isinstance(recorded_pid, int) or isinstance(recorded_pid, bool):
        return False
    target = next((p for p in targets if p.pid == recorded_pid), None)
    if target is None:
        return False

    raw_dir = entry.get("browser_dir")
    where = Path(raw_dir) if isinstance(raw_dir, str) and raw_dir else directory()
    pid_file = where / f"{session_name}.pid"
    try:
        text_pid = pid_file.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if not text_pid.isdigit() or int(text_pid) != recorded_pid:
        return False

    from . import reap as _reap
    try:
        live = _procs.identities([recorded_pid], command=True)
    except _procs.ProcError:
        return False
    found = live.get(recorded_pid)
    if found is None or found[0] != target.start or not _reap.command_matches(found[1], target.cmd):
        return False
    recorded_start = entry.get("start")
    if isinstance(recorded_start, str) and recorded_start and found[0] != _procs.norm(recorded_start):
        return False

    env_bin = os.environ.get("SPAWNFATHER_AGENT_BROWSER_BIN")
    if env_bin is not None:
        binary: Optional[str] = env_bin or None
    else:
        default_dir = Path.home() / ".agent-browser"
        try:
            same_dir = where.resolve() == default_dir.resolve()
        except OSError:
            same_dir = str(where) == str(default_dir)
        binary = shutil.which("agent-browser") if same_dir else None
    if not binary:
        return False
    argv = [binary, "--session", session_name, "close"]
    timeout = min(_defaults.GRACE, max(grace, 5.0))
    try:
        if runner is not None:
            runner(argv, timeout)
        else:
            subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
    except OSError:
        return False
    except subprocess.SubprocessError:
        return True
    return True
