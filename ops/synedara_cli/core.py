"""Operations core (guide Phase 7.1): every command run from code with structured input and result, the
install-wide lock, and the change log (7.0). The CLI (main.py) and run-json go through `execute`."""
import argparse
import contextlib
import fcntl
import getpass
import hashlib
import io
import json
import math
import os
import sys
import time
from datetime import datetime, timezone

from .settings import Install
from .util import (Runner, Session, SynedaraError, begin_changes, end_changes, info, interactive, record_change,
                   set_session, warn)

# A change started without a terminal (cron, scripts) waits this long for a running one; on a terminal
# it fails at once, and a caller from code passes its own wait (default 0). Guide 7.1, recorded in SYN-19.
WAIT_WITHOUT_TERMINAL = 1800
MAX_WAIT = 86400
SOURCES = ("cli", "console", "schedule")
CHANGING = {"install", "configure", "up", "down", "uninstall", "guard", "ingest", "backup", "restore", "upgrade",
            "schedule", "release-workers"}
CHANGING_BANK = {"import-data", "repair", "delete", "remove", "adopt"}
NOT_FINGERPRINTED = {"backups", "logs", "console", ".lock", "alerts.json", "alerts.lock"}  # the watch's own files


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def is_change(args):
    if getattr(args, "preview", False) or getattr(args, "dry_run", False):
        return False
    if args.command == "bank":
        return args.action in CHANGING_BANK
    if args.command == "check":
        return bool(args.accept_diff)
    if args.command == "instructions":
        return bool(getattr(args, "set", None))
    if args.command == "alerts":
        return args.action == "slack"  # the watch keeps only its own state (guide Phase 8)
    return args.command in CHANGING


def current_user():
    try:
        return getpass.getuser()
    except Exception:  # no USER and no passwd entry: the uid still names the account
        return str(os.getuid())


# --- the lock ----------------------------------------------------------------------------

def describe_holder(holder):
    return (f"`synedara {holder.get('operation', '?')}` (from {holder.get('source', '?')}, process "
            f"{holder.get('pid', '?')}, started {holder.get('started', '?')})")


class InstallLock:
    """One change at a time per install: a flock on <runtime>/.lock, which also names its holder. The kernel
    drops the flock when the holding process dies; the holder record it leaves is reported as released.
    A lock file removed while waiting (a purge) is opened again, so two changes never hold different files."""

    def __init__(self, install, operation, source, wait=0):
        self.install, self.operation, self.source, self.wait = install, operation, source, wait
        self.fd = None

    def _holder(self, fd):
        try:
            return json.loads(os.pread(fd, 4096, 0) or b"{}")
        except (ValueError, OSError):
            return {}

    def _open(self):
        runtime = self.install.runtime
        try:
            if not runtime.exists():
                runtime.mkdir(parents=True, exist_ok=True)
                runtime.chmod(0o700)
            fd = os.open(runtime / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as e:
            raise SynedaraError(f"cannot open the install lock {runtime / '.lock'}: {e}")
        try:
            os.fchmod(fd, 0o600)
        except OSError as e:
            os.close(fd)
            raise SynedaraError(f"cannot make the install lock {runtime / '.lock'} private: {e}")
        return fd

    def __enter__(self):
        path = self.install.runtime / ".lock"
        deadline = time.monotonic() + self.wait
        told = False
        fd = self._open()
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    holder = self._holder(fd)
                    if time.monotonic() >= deadline:
                        raise SynedaraError(f"another change is running on {self.install.runtime}: "
                                            f"{describe_holder(holder)}; run this again when it has finished")
                    if not told:
                        warn(f"waiting for {describe_holder(holder)} to finish (up to {int(self.wait)}s) ...")
                        told = True
                    time.sleep(0.2)
                    continue
                try:
                    same = os.fstat(fd).st_ino == os.stat(path).st_ino
                except FileNotFoundError:
                    same = False
                if same:
                    break
                os.close(fd)  # the file was removed while waiting: lock the one that is there now
                fd = self._open()
            previous = self._holder(fd)
            if previous:
                info(f"a lock left by {describe_holder(previous)}, which is no longer running, was released")
            os.ftruncate(fd, 0)
            os.pwrite(fd, json.dumps({"operation": self.operation, "source": self.source, "pid": os.getpid(),
                                      "started": now()}).encode(), 0)
        except OSError as e:
            os.close(fd)
            raise SynedaraError(f"cannot take the install lock {path}: {e}")
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                os.ftruncate(self.fd, 0)
            except OSError:
                pass  # the record is only informative; the flock goes with the close below
            os.close(self.fd)
            self.fd = None


# --- what a run changed, and the change log ----------------------------------------------

def fingerprint(install):
    """sha256 of every runtime file the CLI keeps, by relative path (backups, logs, the Console's own files
    and the lock left out)."""
    root = install.runtime
    if not root.exists():
        return {}
    found = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if relative.parts[0] in NOT_FINGERPRINTED or relative.parts[0].startswith(".alerts.json.") \
                or not path.is_file():  # the watch's temp file while it saves (util.write_text_atomic)
            continue
        try:
            found[str(relative)] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            found[str(relative)] = None
    return found


def changed_files(before, after):
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def log_change(install, entry):
    """Append one line to <runtime>/console/changes.jsonl (0600); never a secret value (only option names)."""
    if not install.runtime.exists():
        return  # purged by this very change
    folder = install.runtime / "console"
    try:
        folder.mkdir(exist_ok=True)
        folder.chmod(0o700)
        fd = os.open(folder / "changes.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError as e:
        warn(f"the change log {folder / 'changes.jsonl'} could not be written: {e}")


# --- the command line, described ---------------------------------------------------------

def _subparsers(parser):
    return next((a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None)


def _final_parser(parser, args):
    words, current = [], parser
    while True:
        sub = _subparsers(current)
        if sub is None:
            return words, current
        word = getattr(args, sub.dest)
        words.append(word)
        current = sub.choices[word]


def described(parser, args):
    """(command words, option names given, positional values) of a parsed command: what the change log
    records. Option values are never recorded."""
    words, current = _final_parser(parser, args)
    options, targets = [], []
    for action in current._actions:
        if action.dest == "help" or isinstance(action, argparse._SubParsersAction):
            continue
        value = getattr(args, action.dest, None)
        if not action.option_strings:
            targets += value if isinstance(value, list) else [value]
        elif value != action.default and value not in (None, []):
            options.append(action.dest)
    return words, sorted(set(options)), [str(t) for t in targets if t is not None]


# --- execute: the one path of every command ----------------------------------------------

class Outcome:
    def __init__(self):
        self.code, self.error, self.changed = 1, None, []


def migrate_settings(install):
    """Before a change, under the install's lock: a settings.env written with its checkout's pins and defaults
    keeps only what was set for the install (once; a reading command takes no lock and writes nothing)."""
    copies = install.migrate_settings()
    if copies:
        text = (f"settings.env: {len(copies)} image pins and defaults copied at install time removed; they follow "
                "the checkout again")
        info(text)
        record_change(text)


def execute(parser, install, runner, args, *, source, user=None, wait=None):
    """Run one parsed command: the lock for changes, the change log, errors as an exit code. A change on a
    runtime directory that does not exist (other than `install`) takes no lock and writes no log."""
    outcome = Outcome()
    changing = is_change(args) and (args.command == "install" or install.runtime.exists())
    if wait is None:
        wait = 0 if interactive() else WAIT_WITHOUT_TERMINAL
    words, options, targets = described(parser, args)
    lock = InstallLock(install, " ".join(words), source, wait) if changing else contextlib.nullcontext()
    try:
        lock.__enter__()
    except SynedaraError as e:
        outcome.code, outcome.error = e.code, str(e)
        return outcome
    except KeyboardInterrupt:
        outcome.code, outcome.error = 130, "interrupted"
        return outcome
    before = fingerprint(install) if changing else {}
    begin_changes()
    try:
        if changing:
            migrate_settings(install)
        outcome.code = args.func(install, runner, args)
        outcome.error = None
    except SynedaraError as e:
        outcome.code, outcome.error = e.code, str(e)
    except KeyboardInterrupt:
        outcome.code, outcome.error = 130, "interrupted"
    finally:
        recorded = end_changes()
        try:
            if changing:
                outcome.changed = changed_files(before, fingerprint(install)) + recorded
                log_change(install, {"time": now(), "user": user or current_user(), "source": source,
                                     "action": " ".join(words), "options": options, "target": targets,
                                     "outcome": "ok" if outcome.code == 0 else "failed", "exit_code": outcome.code,
                                     "changed": outcome.changed})
        finally:
            lock.__exit__(None, None, None)
    return outcome


# --- run: structured input and result ------------------------------------------------------

def _build_argv(parser, request):
    """The request's command words and options mapped onto the CLI's own parser (dest names). Options are
    given as --option=value and positionals after `--`, so no value can be read as an option."""
    command = request.get("command")
    options = request.get("options") or {}
    if not isinstance(command, list) or not command or not all(isinstance(w, str) and w for w in command):
        raise SynedaraError("request: `command` must be a non-empty list of words, e.g. [\"bank\", \"export\"]")
    if not isinstance(options, dict):
        raise SynedaraError("request: `options` must be an object of option names (dest) and values")
    if command[0] == "run-json":
        raise SynedaraError("request: run-json cannot run itself")
    words, current, rest = [], parser, list(command)
    while rest:
        sub = _subparsers(current)
        if sub is None:
            break
        word = rest.pop(0)
        if word not in sub.choices:
            raise SynedaraError(f"request: unknown command {word!r}")
        words.append(word)
        current = sub.choices[word]
    if _subparsers(current) is not None:
        raise SynedaraError(f"request: `{' '.join(words)}` needs one more command word")
    known = {}
    for action in current._actions:
        if action.dest != "help" and not isinstance(action, argparse._SubParsersAction):
            known.setdefault(action.dest, []).append(action)
    unknown = sorted(set(options) - set(known))
    if unknown:
        raise SynedaraError(f"request: unknown option(s) for `{' '.join(words)}`: {', '.join(unknown)}")
    flags, positionals = [], list(rest)
    for action in current._actions:  # the parser's order, never the request's
        if action.option_strings or action.dest not in options:
            continue
        value = options[action.dest]
        positionals += [str(v) for v in value] if isinstance(value, list) else [str(value)]
    for dest, value in options.items():
        actions = known[dest]
        if not actions[0].option_strings:
            continue
        if isinstance(actions[0], (argparse._StoreTrueAction, argparse._StoreFalseAction)):
            if not isinstance(value, bool):
                raise SynedaraError(f"request: option {dest} takes true or false")
            match = next((a for a in actions if a.const is value), None)
            if match is not None:
                flags.append(match.option_strings[-1])
            continue
        if isinstance(actions[0], argparse._AppendAction):
            if not isinstance(value, list):
                raise SynedaraError(f"request: option {dest} takes a list")
            flags += [f"{actions[0].option_strings[-1]}={item}" for item in value]
            continue
        if value is not None:
            if isinstance(value, (dict, list)):
                raise SynedaraError(f"request: option {dest} takes one value")
            flags.append(f"{actions[0].option_strings[-1]}={value}")
    return words + flags + (["--", *positionals] if positionals else [])


def _check_request(request):
    for key in ("runtime_dir", "user"):
        if request.get(key) is not None and not isinstance(request[key], str):
            raise SynedaraError(f"request: `{key}` must be text")
    if request.get("source", "console") not in SOURCES:
        raise SynedaraError(f"request: `source` must be one of {', '.join(SOURCES)}")
    confirm = request.get("confirm") or []
    if not isinstance(confirm, list) or not all(isinstance(k, str) for k in confirm):
        raise SynedaraError("request: `confirm` must be a list of confirmation keys")
    wait = request.get("wait_seconds", 0)
    if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not math.isfinite(wait) \
            or not 0 <= wait <= MAX_WAIT:
        raise SynedaraError(f"request: wait_seconds must be a number of seconds from 0 to {MAX_WAIT}")
    return wait


class _Lines(io.TextIOBase):
    """A text stream that hands every complete line to `emit` (progress events)."""

    def __init__(self, stream, emit):
        self.stream, self.emit, self.buffer = stream, emit, ""

    def writable(self):
        return True

    def write(self, text):
        self.buffer += text
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            self.emit(self.stream, line)
        return len(text)

    def finish(self):
        if self.buffer:
            self.emit(self.stream, self.buffer)
            self.buffer = ""


def run(request, *, runner=None, progress=None, parser=None):
    """One operation from code. `request`: {command: [words], options: {dest: value}, confirm: [keys],
    runtime_dir, source (console, cli or schedule; default console), user, wait_seconds}. Returns {outcome,
    exit_code, error, findings, changed, preview, confirmations}; `progress` receives {event: "line", stream,
    text, time} for every output line. Output capture is per process: run one operation per process at a time
    (run-json does)."""
    if parser is None:
        from .main import parser as build
        parser = build()
    progress = progress or (lambda event: None)

    def emit(stream, text):
        progress({"event": "line", "stream": stream, "text": text, "time": now()})

    def result(outcome, code, error=None, session=None, changed=()):
        session = session or Session()
        findings = list(session.findings) + [item for source in session.finding_sources for item in source.items]
        return {"outcome": outcome, "exit_code": code, "error": error,
                "findings": [{"level": level, "message": message} for level, message in findings],
                "changed": list(changed), "preview": list(session.preview),
                "confirmations": list(session.confirmations), "files": list(session.files)}

    if not isinstance(request, dict):
        return result("invalid", 2, "request: must be a JSON object")
    try:
        wait = _check_request(request)
        argv = _build_argv(parser, request)
    except SynedaraError as e:
        return result("invalid", 2, str(e))
    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(errors):
            args = parser.parse_args(argv)
    except SystemExit:
        return result("invalid", 2, "request: " + (errors.getvalue().strip().splitlines() or ["invalid"])[-1])
    install = Install(request.get("runtime_dir") or args.runtime_dir)
    session = Session(confirmed=request.get("confirm") or [])
    out, err = _Lines("out", emit), _Lines("err", emit)
    set_session(session)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            outcome = execute(parser, install, runner or Runner(), args, source=request.get("source", "console"),
                              user=request.get("user"), wait=wait)
    except Exception as e:  # an unexpected failure is still a result, never a traceback on the event stream
        outcome = Outcome()
        outcome.error = f"{type(e).__name__}: {e}"
    finally:
        set_session(None)
        out.finish()
        err.finish()
    if outcome.code == 0:
        kind = "ok"
    elif any(not c["confirmed"] for c in session.confirmations):
        kind = "declined"
    else:
        kind = "failed"
    return result(kind, outcome.code, outcome.error, session, outcome.changed)


def cmd_run_json(install, runner, args):
    """`synedara run-json`: one request (JSON) on stdin; JSON-line events on stdout, the result last."""
    stdout = sys.stdout

    def write(row):
        stdout.write(json.dumps(row) + "\n")
        stdout.flush()

    try:
        request = json.loads(sys.stdin.read())
    except ValueError as e:
        request = None
        error = f"request: {e}"
    if not isinstance(request, dict):
        write({"event": "result", "outcome": "invalid", "exit_code": 2,
               "error": error if request is None else "request: must be a JSON object",
               "findings": [], "changed": [], "preview": [], "confirmations": []})
        return 2
    if args.runtime_dir and request.get("runtime_dir") is None:
        request["runtime_dir"] = args.runtime_dir
    outcome = run(request, runner=runner, progress=write)
    write({"event": "result", **outcome})
    return outcome["exit_code"]
