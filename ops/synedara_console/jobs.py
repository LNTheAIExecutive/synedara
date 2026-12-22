"""Console jobs (guide Phase 7.0): one operation per process, `synedara run-json`, detached from the Console.

A job's process writes its JSON-line events straight to <runtime>/console/jobs/<id>.jsonl, so it keeps
running when the browser closes and when the Console itself restarts. <id>.json records the request,
the user, the start time and the pid. The status comes from the files: the result line's outcome, or
`running` while the pid lives, or `interrupted` when it is gone without a result. The lock is the
operation's own (synedara_cli.core), so the change log names the Console's user.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from synedara_cli.settings import REPO
from synedara_cli.util import SynedaraError, write_text_atomic

CLI = REPO / "ops" / "synedara"
JOB_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # a file name, never a path
KEEP_DAYS = 30  # job files hold an operation's output; older ones are removed when the list is read


def folder(install):
    path = install.runtime / "console" / "jobs"
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    os.chmod(path, 0o700)
    return path


def start(install, request, user, cleanup=()):
    """Start one operation as a job; returns its id. `source` and `user` are always the Console's. `cleanup`: the
    job's input files (they hold credentials), deleted once it has ended, whatever the outcome, even when the
    operation never started (only paths under <runtime>/console/)."""
    request = {**request, "source": "console", "user": user, "runtime_dir": str(install.runtime)}
    job_id = uuid.uuid4().hex
    jobs = folder(install)
    events = jobs / f"{job_id}.jsonl"
    fd = os.open(events, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        process = subprocess.Popen([sys.executable, str(CLI), "--runtime-dir", str(install.runtime), "run-json"],
                                   stdin=subprocess.PIPE, stdout=fd, stderr=fd, start_new_session=True, text=True)
    except OSError as e:
        _clean(install, {"cleanup": [str(p) for p in cleanup]})  # its inputs hold credentials; no job owns them
        raise SynedaraError(f"cannot start the job: {e}")
    finally:
        os.close(fd)
    record = {"id": job_id, "command": list(request.get("command") or []), "user": user,
              "started": datetime.now(timezone.utc).isoformat(timespec="seconds"), "pid": process.pid,
              "process_start": process_start(process.pid), "cleanup": [str(p) for p in cleanup],
              "request": {k: v for k, v in request.items() if k != "options"}}
    write_text_atomic(jobs / f"{job_id}.json", json.dumps(record) + "\n", 0o600)
    try:
        process.stdin.write(json.dumps(request))
        process.stdin.close()
    except OSError as e:
        raise SynedaraError(f"cannot hand the request to the job: {e}")
    # The job runs on its own: the Console never waits for it (a reaper thread collects its exit status).
    threading.Thread(target=process.wait, daemon=True).start()
    return job_id


def process_start(pid):
    """The process's start time in clock ticks since boot (/proc/<pid>/stat, field 22), or None when it is gone.
    A pid is reused after a reboot or a wrap; the pid and its start time together name one process."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read()
    except OSError:
        return None
    fields = stat[stat.rindex(")") + 2:].split()  # the name in parentheses may hold spaces
    return int(fields[19]) if fields[0] != "Z" else None  # a zombie has finished


def _alive(record):
    started = process_start(record["pid"])
    return started is not None and started == record.get("process_start")


def status(install, job_id, after=0):
    """{id, command, user, started, request, status, result, events[after:], count}, or None when unknown."""
    if not JOB_ID.match(job_id or ""):
        return None
    jobs = install.runtime / "console" / "jobs"
    record_path, events_path = jobs / f"{job_id}.json", jobs / f"{job_id}.jsonl"
    if not record_path.is_file():
        return None
    try:
        record = json.loads(record_path.read_text())
        lines = events_path.read_text().splitlines() if events_path.exists() else []
    except (OSError, ValueError) as e:
        raise SynedaraError(f"cannot read job {job_id}: {e}")
    events, result = [], None
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            row = {"event": "line", "stream": "err", "text": line}  # output of a process that never got going
        if row.get("event") == "result":
            result = row
        else:
            events.append(row)
    if result is not None:
        state = result.get("outcome", "failed")
    elif _alive(record):
        state = "running"
    else:
        state = "interrupted"
    if state != "running" and record.get("cleanup"):
        _clean(install, record)
        record = {k: v for k, v in record.items() if k != "cleanup"}
        write_text_atomic(record_path, json.dumps(record) + "\n", 0o600)
    return {**record, "status": state, "result": result, "events": events[after:], "count": len(events)}


def _clean(install, record):
    console = (install.runtime / "console").resolve()
    for path in map(Path, record["cleanup"]):
        resolved = path.resolve()
        if console not in resolved.parents:
            continue  # never anything outside the Console's own folder
        if resolved.is_dir():
            shutil.rmtree(resolved, ignore_errors=True)
        else:
            resolved.unlink(missing_ok=True)


def cancel(install, job_id):
    """Stops a running job (SIGTERM) when its process is still the one started; the record says cancelled."""
    record_path = install.runtime / "console" / "jobs" / f"{job_id}.json"
    job = status(install, job_id)
    if job is None or job["status"] != "running":
        raise SynedaraError(f"job {job_id} is not running")
    record = json.loads(record_path.read_text())
    write_text_atomic(record_path, json.dumps({**record, "cancelled": True}) + "\n", 0o600)
    if not _alive(record):
        return  # it ended just now; its pid may be another process already
    try:
        os.killpg(record["pid"], signal.SIGTERM)  # its own session (start_new_session): its children too
    except ProcessLookupError:
        pass


def sweep(install):
    """The inputs of every job that has ended are deleted (status() does it), even when no page asks for it."""
    for path in (install.runtime / "console" / "jobs").glob("*.json"):
        try:
            if JOB_ID.match(path.stem) and json.loads(path.read_text()).get("cleanup"):
                status(install, path.stem)
        except (OSError, ValueError, SynedaraError):
            continue


def recent(install, limit=100):
    """The newest jobs first; job files older than KEEP_DAYS are removed (finished jobs only)."""
    jobs = install.runtime / "console" / "jobs"
    if not jobs.is_dir():
        return []
    cutoff = time.time() - KEEP_DAYS * 86400
    for path in jobs.glob("*.json"):
        job = status(install, path.stem) if JOB_ID.match(path.stem) else None
        if job and job["status"] != "running" and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
            path.with_suffix(".jsonl").unlink(missing_ok=True)
    ids = sorted((p.stem for p in jobs.glob("*.json") if JOB_ID.match(p.stem)),
                 key=lambda i: (jobs / f"{i}.json").stat().st_mtime, reverse=True)
    return [status(install, i) for i in ids[:limit]]
