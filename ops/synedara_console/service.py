"""`synedara console run|start|stop|status|ensure|enable|disable|reset-password` (guide Phase 7.0, 7.2).

Start at boot and after a crash: two lines in the operator's crontab, marked with this install, as the
schedule's are (schedule.py): `@reboot … console ensure` and `* * * * * … console ensure`. No root and no
system configuration (guide 7.0); `install` enables it, `uninstall` disables it. `console stop` leaves a mark
that `ensure` honours until `console start`. Cron runs with a minimal environment: `enable` records the
enabling shell's PATH and Docker variables, and `start` and `ensure` restore them for the Console and its jobs.
"""
import contextlib
import fcntl
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from synedara_cli import schedule
from synedara_cli.settings import CONSOLE_KEYS, REPO
from synedara_cli.util import SynedaraError, info, write_text_atomic

from . import auth

CLI = REPO / "ops" / "synedara"
START_SECONDS = 15
# What docker and compose read from the environment (rootless Docker: DOCKER_HOST or XDG_RUNTIME_DIR).
ENV_KEYS = ("PATH", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
            "XDG_RUNTIME_DIR")


def stopped_file(install):
    return install.runtime / "console" / "stopped"


def environment_file(install):
    return install.runtime / "console" / "environment.json"


def record_environment(install):
    """The enabling shell's PATH and Docker variables, for a start from cron; kept when docker is not found
    here (a record from a shell where it worked stays)."""
    if not shutil.which("docker"):
        return
    auth.folder(install)
    write_text_atomic(environment_file(install),
                      json.dumps({k: os.environ[k] for k in ENV_KEYS if k in os.environ}) + "\n", 0o600)


def restore_environment(install):
    """The recorded variables this process lacks (PATH when docker is not on it); returns what is still
    missing, as messages."""
    try:
        recorded = json.loads(environment_file(install).read_text())
    except (FileNotFoundError, ValueError):
        recorded = {}
    if not isinstance(recorded, dict):
        recorded = {}
    for key, value in recorded.items():
        if key in ENV_KEYS and key != "PATH" and isinstance(value, str):
            os.environ.setdefault(key, value)
    if not shutil.which("docker") and isinstance(recorded.get("PATH"), str):
        os.environ["PATH"] = recorded["PATH"] + os.pathsep + os.environ.get("PATH", "")
    if shutil.which("docker"):
        return []
    return [f"docker is not on this process's PATH ({os.environ.get('PATH', '')}): run `synedara console enable` "
            "from a shell where `docker info` works, so that its PATH and Docker settings are recorded"]


@contextlib.contextmanager
def start_lock(install):
    """One start at a time for this install: install, restart and cron's ensure never race for the port."""
    folder = auth.folder(install)
    with open(folder / "start.lock", "a") as handle:
        os.chmod(folder / "start.lock", 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def marker(install):
    return f"# synedara-console {install.runtime}"


def pid_file(install):
    return install.runtime / "console" / "console.pid"


def output_file(install):
    return install.runtime / "logs" / "console.out"


def started_on_file(install):
    return install.runtime / "console" / "started-on.json"


def started_on(install):
    """The Console settings the Console last listened with (only those keys), or None before a record exists."""
    try:
        found = json.loads(started_on_file(install).read_text())
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(found, dict):
        return None
    return {k: v for k, v in found.items() if k in CONSOLE_KEYS and isinstance(v, str)}


def remember(install, settings, log):
    """Written by the Console itself, from the settings it listens with, in a file of its own (a start from cron
    holds no install lock); restored when a restart on new settings fails."""
    try:
        write_text_atomic(started_on_file(install),
                          json.dumps({k: settings.get(k, "") for k in CONSOLE_KEYS}) + "\n", 0o600)
    except OSError as e:
        log.warning("the settings it listens with were not recorded (%s); a failed restart restores those the "
                    "restart found", e)
        with contextlib.suppress(OSError):
            started_on_file(install).unlink(missing_ok=True)  # never an older record


def address(install):
    settings = install.settings()
    bind = settings.get("SYNEDARA_CONSOLE_BIND", "0.0.0.0")
    host = socket.gethostname() if bind in ("0.0.0.0", "::", "") else (f"[{bind}]" if ":" in bind else bind)
    scheme = "https" if settings.get("SYNEDARA_CONSOLE_TLS") == "on" else "http"
    return f"{scheme}://{host}:{settings.get('SYNEDARA_CONSOLE_PORT', '8754')}"


def running_pid(install):
    """The Console's pid when it runs for this install (its command line names it), else None."""
    try:
        pid = int(pid_file(install).read_text().strip())
    except (FileNotFoundError, ValueError):
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            words = [w.decode(errors="replace") for w in f.read().split(b"\0") if w]
    except OSError:
        return None
    names_it = any(Path(w).expanduser().resolve() == install.runtime for w in words if "/" in w)
    return pid if "console" in words and "run" in words and names_it else None


def run(install):
    """Serve in the foreground until SIGTERM. The pid file is written once the port is bound."""
    from . import server
    httpd = server.make_server(install)
    folder = auth.folder(install)
    remember(install, httpd.settings, httpd.log)
    (folder / "console.pid").write_text(f"{os.getpid()}\n")
    os.chmod(folder / "console.pid", 0o600)
    httpd.log.info("started on %s (process %d)", address(install), os.getpid())
    signal.signal(signal.SIGTERM, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        httpd.log.info("stopped (process %d)", os.getpid())
        if running_pid(install) == os.getpid():
            pid_file(install).unlink(missing_ok=True)


def start(install):
    """Run the Console detached and wait until it listens; its own error is reported when it cannot. A start
    clears a `console stop`."""
    with start_lock(install):
        stopped_file(install).unlink(missing_ok=True)
        return _start(install)


def _start(install):
    pid = running_pid(install)
    if pid:
        info(f"Synedara Console: already running at {address(install)} (process {pid})")
        return pid
    auth.folder(install)
    output = output_file(install)
    output.parent.mkdir(parents=True, exist_ok=True)
    offset = output.stat().st_size if output.exists() else 0
    with open(output, "a") as out:
        child = subprocess.Popen([sys.executable, str(CLI), "--runtime-dir", str(install.runtime), "console", "run"],
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if child.poll() is not None:
            with open(output) as f:
                f.seek(offset)
                reason = f.read().strip().splitlines()
            raise SynedaraError("the Synedara Console did not start: "
                                + (reason[-1] if reason else f"it exited with status {child.returncode}"))
        if running_pid(install) == child.pid:
            info(f"Synedara Console: running at {address(install)} (process {child.pid})")
            return child.pid
        time.sleep(0.1)
    raise SynedaraError(f"the Synedara Console did not start within {START_SECONDS}s; see {output}")


def stop(install):
    """Stop the Console; it stays stopped (cron's ensure leaves it alone) until `console start`."""
    with start_lock(install):
        write_text_atomic(stopped_file(install), "stopped by `synedara console stop`\n", 0o600)
        _stop(install)


def _stop(install):
    pid = running_pid(install)
    if not pid:
        info("Synedara Console: not running; it stays stopped until `synedara console start`")
        return
    os.kill(pid, signal.SIGTERM)
    for _ in range(100):
        if running_pid(install) != pid:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, signal.SIGKILL)
    pid_file(install).unlink(missing_ok=True)
    info(f"Synedara Console: stopped (process {pid}); it stays stopped until `synedara console start`")


def ensure(install):
    """Cron's check: start the Console when it is not running, unless `console stop` stopped it."""
    with start_lock(install):
        if stopped_file(install).exists() or running_pid(install):
            return
        missing = restore_environment(install)
        for message in missing:
            info(f"Synedara Console: {message}")
        _start(install)


def lines(install):
    cli = shlex.quote(str(CLI))
    runtime = shlex.quote(str(install.runtime))
    log = shlex.quote(str(output_file(install)))
    return [f"@reboot {cli} --runtime-dir {runtime} console ensure >> {log} 2>&1 {marker(install)}",
            f"* * * * * {cli} --runtime-dir {runtime} console ensure >> {log} 2>&1 {marker(install)}"]


def enable(install, runner):
    record_environment(install)
    kept = [line for line in schedule.current(runner) if not line.endswith(marker(install))]
    schedule.write(runner, kept + lines(install))


def disable(install, runner):
    existing = schedule.current(runner)
    kept = [line for line in existing if not line.endswith(marker(install))]
    if kept != existing:
        schedule.write(runner, kept)


def cmd_console(install, runner, args):
    action = args.action
    if action == "run":
        run(install)
    elif action == "start":
        for message in restore_environment(install):
            info(f"Synedara Console: {message}")
        start(install)
    elif action == "stop":
        stop(install)
    elif action == "ensure":
        ensure(install)
        from . import backups_page, bank_data_page, banks_page, jobs, settings_page
        jobs.sweep(install)  # inputs of ended jobs, expired reviews, unconfirmed uploads and old exports
        banks_page.sweep(install)
        bank_data_page.prune_exports(install)
        backups_page.sweep_uploads(install)
        settings_page.sweep(install)
    elif action == "status":
        pid = running_pid(install)
        if pid:
            info(f"Synedara Console: running at {address(install)} (process {pid})")
            return 0
        info(f"Synedara Console: not running (it listens at {address(install)} when started)")
        return 1
    elif action == "enable":
        enable(install, runner)
        info("Synedara Console: starts at boot and is restarted within a minute after a crash (crontab)")
    elif action == "disable":
        disable(install, runner)
        info("Synedara Console: no longer started at boot")
    elif action == "reset-password":
        from synedara_cli import core
        accounts = auth.Accounts(install)
        code = accounts.new_setup_code()
        accounts.disable_password()  # a reset means the old password no longer signs in
        accounts.end_sessions()
        core.log_change(install, {"time": core.now(), "user": core.current_user(), "source": "cli",
                                  "action": "console reset-password", "options": [], "target": [accounts.user() or ""],
                                  "outcome": "ok", "exit_code": 0, "changed": ["console/admin.json"]})
        info(f"Every Console session has ended and the old password no longer signs in. Set a new admin password "
             f"at {address(install)}/setup with this one-time code (valid {auth.SETUP_CODE_HOURS} hours):\n  {code}")
    return 0
