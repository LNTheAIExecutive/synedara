"""Shared helpers: errors, output, env files, subprocess runner, prompts."""
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


class SynedaraError(Exception):
    """A failure the operator must see. `code` becomes the exit status."""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def info(message):
    print(message, flush=True)


def warn(message):
    print(f"WARNING: {message}", file=sys.stderr, flush=True)


# --- env files ---------------------------------------------------------------------------

def read_env(path):
    """KEY=VALUE lines; blank lines and # comments ignored. Missing file -> {}."""
    path = Path(path)
    if not path.exists():
        return {}
    values = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition("=")
        if not sep or not key.strip():
            raise SynedaraError(f"{path}:{number}: not a KEY=VALUE line")
        values[key.strip()] = value.strip()
    return values


def write_text_atomic(path, text, mode=0o600):
    """Write via a temp file in the same directory, with `mode` set before any content."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def write_env(path, values, header=None, mode=0o600):
    lines = [f"# {line}" for line in (header or "").splitlines()]
    for key, value in values.items():
        if not key or "=" in key or any(c.isspace() or not c.isprintable() for c in key):
            raise SynedaraError(f"{key!r}: not a setting name (no '=', spaces or line breaks)")
        if "\n" in str(value) or "\r" in str(value):
            raise SynedaraError(f"{key}: value must be a single line")
        lines.append(f"{key}={value}")
    write_text_atomic(path, "\n".join(lines) + "\n", mode)


# --- subprocess --------------------------------------------------------------------------

# Every external command ends: calls that take longer (pulls, data copies, compose) pass their own timeout.
DEFAULT_TIMEOUT = 300
HEARTBEAT = 30  # a command still running after this many seconds says so, then again every as many
VERBS = ("pull", "up", "run", "exec", "cp", "stop", "start", "restart", "down", "logs", "inspect", "build", "rm")


def command_words(args):
    """What a progress line names: the program, `compose`, and the first Docker verb; never an argument value."""
    words = [str(args[0])] + (["compose"] if len(args) > 1 and args[1] == "compose" else [])
    verb = next((str(a) for a in args[1:] if a in VERBS), None)
    return " ".join(words + ([verb] if verb else []))


class _Heartbeat:
    """Says every HEARTBEAT seconds that a command is still running (long pulls are otherwise silent)."""

    def __init__(self, args):
        self.words, self.started, self.done = command_words(args), time.monotonic(), threading.Event()
        self.thread = threading.Thread(target=self.beat, daemon=True)

    def beat(self):
        while not self.done.wait(HEARTBEAT):
            info(f"    still running: {self.words} ({time.monotonic() - self.started:.0f} s)")

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        self.thread.join()


class Runner:
    """Runs external commands. Tests replace it with a fake that records calls."""

    def run(self, args, *, check=True, capture=True, input_text=None, env=None, timeout=DEFAULT_TIMEOUT, cwd=None):
        try:
            with _Heartbeat(args):
                result = subprocess.run(
                    args, input=input_text, text=True, capture_output=capture, env=env, timeout=timeout, cwd=cwd
                )
        except FileNotFoundError:
            raise SynedaraError(f"command not found: {args[0]}")
        except subprocess.TimeoutExpired:
            command = " ".join(map(str, args[:3]))
            then = ("check that the Docker daemon answers (`docker info`; restart the Docker service if it hangs), "
                    "then run the operation again" if str(args[0]) == "docker" else "run the operation again")
            raise SynedaraError(f"{command} did not finish within {timeout:g} s and was stopped: {then}")
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip() if capture else ""
            raise SynedaraError(f"{' '.join(map(str, args[:6]))} failed (exit {result.returncode})"
                                + (f":\n{detail}" if detail else ""))
        return result


# --- prompts ---------------------------------------------------------------------------

_current = threading.local()


class Session:
    """An operation run from code (core.run): no terminal is read, confirmations come from the request
    by key, and findings, changes and preview lines are recorded for the structured result."""

    def __init__(self, confirmed=()):
        self.confirmed = set(confirmed)
        self.confirmations = []   # {key, question, confirmed}
        self.findings = []        # (level, message)
        self.finding_sources = []  # objects with .items [(level, message)]
        self.preview = []
        self.files = []           # {kind, path}: files the operation wrote, for a page to offer


def session():
    return getattr(_current, "session", None)


def set_session(value):
    _current.session = value


def from_console():
    """Is this run from code, i.e. a Console job? Its errors then name the Console's way, not CLI flags."""
    return session() is not None


def record_finding(level, message):
    if session():
        session().findings.append((level, message))


def begin_changes():
    """Collect the engine-side changes one command makes (core.execute; CLI and code alike)."""
    _current.changes = []


def end_changes():
    changes, _current.changes = getattr(_current, "changes", None) or [], None
    return changes


def record_change(text):
    if getattr(_current, "changes", None) is not None:
        _current.changes.append(text)


def record_confirmation(key, question, confirmed):
    """A confirmation answered other than through confirm() (e.g. an id typed again), for the result."""
    if session():
        session().confirmations.append({"key": key, "question": question, "confirmed": confirmed})


def record_preview(text):
    if session():
        session().preview.append(text)


def record_file(kind, path):
    if session():
        session().files.append({"kind": kind, "path": str(path)})


def interactive():
    return session() is None and sys.stdin.isatty() and sys.stdout.isatty()


def ask(question, default=None):
    if not interactive():
        raise SynedaraError(f"missing value and no terminal to ask: {question}")
    suffix = f" [{default}]" if default else ""
    answer = input(f"{question}{suffix}: ").strip()
    return answer or (default or "")


def confirm(question, assume_yes=False, key=None):
    """True only on an explicit yes. Without a terminal and without --yes: refuse. From code (a session),
    a key the request confirms is a yes and any other a no, recorded for the caller to ask and run again."""
    current = session()
    if current is not None:
        answer = bool(assume_yes) or key in current.confirmed
        current.confirmations.append({"key": key, "question": question, "confirmed": answer})
        return answer
    if assume_yes:
        return True
    if not interactive():
        raise SynedaraError(f"{question} — needs confirmation; re-run with --yes to confirm non-interactively")
    return input(f"{question} [y/N]: ").strip().lower() in ("y", "yes")


def asked(question, key):
    """confirm() where no terminal means no (a question the CLI only asks when it can)."""
    return (interactive() or session() is not None) and confirm(question, key=key)
