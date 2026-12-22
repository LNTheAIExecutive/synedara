"""Daily `guard` and `check`, and the LLM watch every few minutes (guide Phase 8), in the operator's crontab
(guide §4 Operations).

Only lines carrying this install's marker are ever added or removed; everything else in
the crontab is left byte for byte.
"""
import shlex

from .cron import parse
from .settings import REPO
from .util import SynedaraError


def marker(install):
    return f"# synedara-managed {install.runtime}"


def lines(install, settings):
    cli = shlex.quote(str(REPO / "ops" / "synedara"))
    runtime = shlex.quote(str(install.runtime))
    logs = install.runtime / "logs"
    entries = []
    for command, key, log_name in (("guard", "SYNEDARA_SCHEDULE_GUARD", "guard"),
                                   ("check", "SYNEDARA_SCHEDULE_CHECK", "check"),
                                   ("alerts watch", "SYNEDARA_SCHEDULE_WATCH", "watch")):
        when = settings[key]
        try:
            parse(when)
        except SynedaraError as e:
            raise SynedaraError(f"{key}: {e}")
        log = shlex.quote(str(logs / f"{log_name}.log"))
        entries.append(f"{when} {cli} --runtime-dir {runtime} --source schedule {command} >> {log} 2>&1 "
                       f"{marker(install)}")
    return entries


def current(runner):
    result = runner.run(["crontab", "-l"], check=False)
    if result.returncode != 0:
        if "no crontab" in (result.stderr or "").lower():
            return []
        raise SynedaraError(f"crontab -l failed: {(result.stderr or '').strip()}")
    return result.stdout.splitlines()


def write(runner, entries):
    runner.run(["crontab", "-"], input_text="\n".join(entries) + ("\n" if entries else ""))


def installed(install, runner):
    """This install's lines in the crontab now."""
    return [line for line in current(runner) if line.endswith(marker(install))]


def install(install, runner, settings):
    (install.runtime / "logs").mkdir(parents=True, exist_ok=True)
    kept = [line for line in current(runner) if not line.endswith(marker(install))]
    write(runner, kept + lines(install, settings))
    install.save_state(schedule=True)


def remove(install, runner):
    existing = current(runner)
    kept = [line for line in existing if not line.endswith(marker(install))]
    if kept != existing:
        write(runner, kept)
    if install.state_file.exists():
        install.save_state(schedule=False)


def cmd_schedule(install_, runner, args):
    if args.action == "install":
        install(install_, runner, install_.settings())
        print("Scheduled guard, check and the LLM watch.")
    else:
        remove(install_, runner)
        print("Removed the guard, check and LLM watch schedule.")
    return 0
