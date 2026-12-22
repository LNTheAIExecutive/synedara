"""The engine's provider list for the Console (guide Phase 7.3, 7.4): read by an `llm providers` job, because it
may first pull the engine image, and kept in <runtime>/console/providers.json once the job has answered, for
that engine image: another image (an upgrade, an override) needs the list again."""
import json

from synedara_cli.llm_engine import running_engine_image
from synedara_cli.util import write_text_atomic
from . import auth, jobs


def _cache(install):
    return install.runtime / "console" / "providers.json"


def provider_list(install):
    """[{name, requires_key, default_model}], or None until the job has answered."""
    path = _cache(install)
    try:
        record = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        record = {}
    image = running_engine_image(install)
    if record.get("image") != image:
        return None
    if record.get("providers"):
        return record["providers"]
    job = jobs.status(install, record["job"]) if record.get("job") else None
    if job and job["status"] == "ok":
        for event in reversed(job["events"]):
            try:
                rows = json.loads(event.get("text", ""))
            except ValueError:
                continue
            if isinstance(rows, list):
                write_text_atomic(path, json.dumps({"image": image, "providers": rows}) + "\n", 0o600)
                return rows
    return None


def last_job(install):
    try:
        job_id = json.loads(_cache(install).read_text()).get("job")
    except (FileNotFoundError, ValueError):
        return None, None
    return job_id, (jobs.status(install, job_id) if job_id else None)


def load_providers(install, user):
    job_id = jobs.start(install, {"command": ["llm", "providers"]}, user=user)
    auth.folder(install)
    write_text_atomic(_cache(install), json.dumps({"image": running_engine_image(install), "job": job_id}) + "\n",
                      0o600)
    return job_id
