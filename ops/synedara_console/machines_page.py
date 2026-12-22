"""The Machines page (guide Phase 7.9): connect a machine through an enrollment that runs as a job in the
background (`client enroll`, which takes no lock), with its routing sent along with the credentials; the
enrollment's state; the machines with the plugin version they run. The server never pushes to machines.
"""
import importlib.machinery
import importlib.util
import json
import os
import secrets
import time
from html import escape

from synedara_cli import clients, enroll, settings as core_settings
from synedara_cli.operations import plugin_version
from synedara_cli.settings import REPO
from synedara_cli.util import Runner, SynedaraError, write_text_atomic
from . import auth, jobs, pages

MINUTES = ("10", "30", "60")
CLIENT = REPO / "plugin" / "public" / "synedara-client"
ALL = "all"  # the installer connects every agent it detects on the machine (`--agents all`)
LATER = ("An AI tool installed on the machine later is connected by running <code>python3 synedara-client update</code> "
         "there (with all agents; no new code is needed).")


def agent_names():
    """The agents the client knows (its own list, so the page never offers one it refuses)."""
    loader = importlib.machinery.SourceFileLoader("synedara_client_agents", str(CLIENT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return sorted(module.HARNESSES)


def machine_rows(install):
    """(rows, warning): the registry with last seen from the gateway log; the log unreadable is a warning."""
    try:
        registry, warning = clients.refresh(install, Runner(), write=False), None
    except SynedaraError as e:
        registry, warning = clients.load(install), str(e)
    required = plugin_version()
    rows = ""
    for key, entry in sorted(registry.items()):
        version = clients.version_of(entry) or "?"
        mark = f' <strong class="error">differs from {escape(required)}</strong>' if version != required else ""
        status = (pages.badge("connected", "ok") if clients.confirmed(entry) else
                  escape("enrolled, not confirmed: no finished install reported yet"))
        rows += (f'<tr><th scope="row">{escape(entry.get("host") or key)}</th><td>{status}</td>'
                 f'<td>{escape(", ".join(entry.get("agents") or []) or "?")}</td>'
                 f'<td>{escape(entry.get("plugin_version") or "?")}</td><td>{escape(version)}{mark}</td>'
                 f'<td>{escape(entry.get("last_seen") or "never seen")}</td></tr>')
    rows = rows or '<tr><td colspan="6">No machine is connected yet.</td></tr>'
    return rows, warning


def page(user, csrf, install, values=None, errors=None):
    values, errors = values or {}, errors or {}
    settings = install.settings()
    rows, warning = machine_rows(install)
    listing = ((f'<p class="error" role="alert">{escape(warning)}; shown as recorded.</p>' if warning else "")
               + '<div class="table"><table><caption>Machines</caption><thead><tr><th scope="col">Machine</th>'
                 '<th scope="col">Status</th>'
                 '<th scope="col">Agents</th><th scope="col">Plugin handed over</th><th scope="col">Plugin last seen'
                 f'</th><th scope="col">Last seen</th></tr></thead><tbody>{rows}</tbody></table></div>')
    if not settings.get("SYNEDARA_LAN_URL"):
        connect = ("<section><h2>Connect a machine</h2><p>First, the address machines reach this server at.</p>"
                   f'<form method="post" action="/machines/address" novalidate>{pages.hidden(csrf)}'
                   + pages.field("lan_url", "Server address for machines (SYNEDARA_LAN_URL)", value=values.get("lan_url"),
                                 error=errors.get("lan_url"), hint="e.g. http://memory.example.lan:8750")
                   + '<button type="submit">Save the address</button></form></section>')
    else:
        banks = [(b["id"], b["id"]) for b in install.banks()]
        chosen = values.get("agents") if "agents" in values else [ALL]  # a new form: all agents
        agents = pages.checkbox(f"agent-{ALL}", "All agents on the machine (detected there)", checked=ALL in chosen,
                                hint="Or tick the agents to connect instead.")
        agents += "".join(pages.checkbox(f"agent-{name}", name, checked=name in chosen) for name in agent_names())
        agents_error = (f'<p class="error" id="agents-error">{escape(errors["agents"])}</p>'
                        if errors.get("agents") else "")
        connect = ("<section><h2>Connect a machine</h2>"
                   f'<form method="post" action="/machines/connect" novalidate>{pages.hidden(csrf)}'
                   + pages.select("bank", "Default bank", banks, values.get("bank", banks[0][0] if banks else ""),
                                  error=errors.get("bank"))
                   + pages.select("minutes", "Open for", [(m, f"{m} minutes") for m in MINUTES],
                                  values.get("minutes", "10"), error=errors.get("minutes"))
                   + f'<fieldset id="agents" class="choices" tabindex="-1"><legend>Agents on the machine</legend>{agents_error}'
                     f"{agents}<p>{LATER}</p></fieldset>"
                   + pages.textarea("map", "Paths to banks (one PATH=BANK per line, optional)", values.get("map", ""),
                                    error=errors.get("map"), rows=3,
                                    hint="Work under PATH goes to BANK; the longest matching path wins; ~ is the home.")
                   + pages.field("tags", "Tags (comma-separated, optional)", value=values.get("tags"),
                                 error=errors.get("tags"), hint="{hostname} becomes the machine's short host name.")
                   + pages.textarea("opt_in", "Opt-in paths (one per line, optional)", values.get("opt_in", ""),
                                    error=errors.get("opt_in"), rows=2)
                   + pages.checkbox("opt_in_only", "Memory only under the opt-in and mapped paths",
                                    checked=values.get("opt_in_only") == "yes",
                                    hint="Unticked, memory is kept everywhere on the machine, opt-in paths too.")
                   + '<button type="submit">Issue a one-time code</button></form></section>')
    body = ("<p>Machines fetch their settings themselves (connect, update, set); nothing is pushed to them.</p>"
            + connect + "<section><h2>Machines</h2>" + listing + "</section>")
    return pages.layout("Machines", body, user=user, csrf=csrf, errors=errors, current="/machines")


def check_connect(form, install):
    """(options, routing, values, errors)."""
    values = {k: form.get(k, "") for k in ("bank", "minutes", "map", "tags", "opt_in", "opt_in_only")}
    known = agent_names()
    values["agents"] = [name for name in [ALL, *known] if form.get(f"agent-{name}") == "yes"]
    errors, banks = {}, install.banks()
    if values["bank"] not in {b["id"] for b in banks}:
        errors["bank"] = f"{values['bank']!r} is not one of the configured banks"
    if values["minutes"] not in MINUTES:
        errors["minutes"] = "10, 30 or 60 minutes"
    if not values["agents"]:
        errors["agents"] = "Choose all agents, or at least one agent."
    elif ALL in values["agents"] and len(values["agents"]) > 1:
        errors["agents"] = "Choose either all agents or specific ones, not both."
    mapping = {}
    for line in values["map"].splitlines():
        if not line.strip():
            continue
        path, sep, bank = line.rpartition("=")
        if not sep or not path.strip() or not bank.strip():
            errors["map"] = f"Each line is PATH=BANK, got {line.strip()!r}"
            break
        mapping[path.strip()] = bank.strip()
    routing = {}
    if mapping:
        routing["mapPathToBank"] = mapping
    tags = [t.strip() for t in values["tags"].split(",") if t.strip()]
    if tags:
        routing["retainTags"] = tags
    paths = [p.strip() for p in values["opt_in"].splitlines() if p.strip()]
    if paths:
        routing["optInPaths"] = paths
    if values["opt_in_only"] == "yes":
        routing["optInOnly"] = True
        if not paths and not mapping:
            errors["opt_in"] = ("Memory only under opt-in and mapped paths needs at least one of them; without, "
                                "memory would be off everywhere on the machine.")
    elif paths:
        routing["optInOnly"] = False  # the client turns it on with paths unless told otherwise
    if "map" not in errors:
        try:
            enroll.check_routing(routing, banks)
        except SynedaraError as e:
            errors["map" if "configured banks" in str(e) else "tags"] = str(e).replace("--routing-file: ", "")
    return {"bank": values["bank"], "minutes": values["minutes"]}, routing, values, errors


def open_enrollment(install):
    """The job id of an enrollment still waiting, or None (its listener holds the enrollment port)."""
    for path in (install.runtime / "console" / "enrollments").glob("*.json"):
        try:
            job = jobs.status(install, json.loads(path.read_text())["job"])
        except (OSError, ValueError, KeyError, SynedaraError) as e:
            raise SynedaraError(f"enrollment record {path.name} cannot be read ({e}); move it aside")
        if job is None:
            path.unlink(missing_ok=True)  # its job's files are gone (30 days): nothing left to show
        elif job["status"] == "running":
            return job["id"]
    return None


def is_enrollment(install, job_id):
    """Only an enrollment the Console started can be cancelled from this page."""
    record = install.runtime / "console" / "enrollments" / f"{job_id}.json"
    job = jobs.status(install, job_id) if record.exists() else None
    return bool(job) and job.get("command") == ["client", "enroll"]


def start(install, user, options, routing, agents):
    """The code and the routing in a 0600 folder (the job's cleanup), then the job; the enrollment recorded."""
    folder = auth.folder(install) / f"enroll-input-{secrets.token_hex(16)}"
    folder.mkdir(mode=0o700)
    os.chmod(folder, 0o700)
    write_text_atomic(folder / "code", enroll.new_code(), 0o600)
    write_text_atomic(folder / "routing.json", json.dumps(routing) + "\n", 0o600)
    job_id = jobs.start(install, {"command": ["client", "enroll"], "options": {
        **options, "code_file": str(folder / "code"), "routing_file": str(folder / "routing.json")}},
        user=user, cleanup=[folder])
    records = auth.folder(install) / "enrollments"
    records.mkdir(mode=0o700, exist_ok=True)
    write_text_atomic(records / f"{job_id}.json", json.dumps({
        "job": job_id, "created": time.time(), "minutes": int(options["minutes"]), "agents": agents,
        "bank": options["bank"], "code_file": str(folder / "code")}) + "\n", 0o600)
    return job_id


def enrollment_page(user, csrf, install, job_id):
    try:
        record = json.loads((install.runtime / "console" / "enrollments" / f"{job_id}.json").read_text())
    except (OSError, ValueError):
        return 404, pages.message_page("Not found", "There is no such enrollment.", user=user, csrf=csrf)
    job = jobs.status(install, job_id) or {"status": "interrupted"}
    error = ((job.get("result") or {}).get("error") or "")
    if job["status"] == "running":
        settings = install.settings()
        server = settings["SYNEDARA_LAN_URL"].rstrip("/")
        try:
            code = open(record["code_file"]).read().strip()
        except OSError:
            code = "(the code is no longer readable: cancel and issue a new one)"
        until = time.strftime("%H:%M", time.localtime(record["created"] + record["minutes"] * 60))
        command = (f"curl -fsS {server}/synedara/synedara-client -o synedara-client && python3 synedara-client "
                   f"connect --server {server} --enroll-port {settings['SYNEDARA_ENROLL_PORT']} --code {code} "
                   f"--agents {','.join(record['agents'])}")
        body = (f"<section><p>Waiting for the machine until {escape(until)} (one machine, bank "
                f"{escape(record['bank'])}). On the machine, run:</p>"
                + pages.textarea("enroll-command", "The command for the machine", command, rows=4, readonly=True)
                + '<p><button type="button" class="secondary" data-copy="enroll-command">Copy the command</button> '
                  '<span id="copy-status" role="status"></span></p>'
                + "<p>The routing chosen here is sent with the credentials; no routing options are needed on the "
                  "machine.</p>"
                + (f"<p>{LATER}</p>" if ALL in record["agents"] else "")
                + f'<form method="post" action="/machines/enroll/{escape(job_id)}/cancel">{pages.hidden(csrf)}'
                  '<button type="submit" class="danger">Cancel: the code stops working</button></form></section>')
    elif job["status"] == "ok":
        body = ("<p>Used: the machine took the credentials. It shows as connected in the list once its install "
                "reports back; until then it is listed as enrolled, not confirmed. If its install failed, the "
                "command on the machine says what to do next.</p>")
    elif job["status"] == "interrupted" and job.get("cancelled"):
        body = "<p>Cancelled: the code no longer works.</p>"
    elif "too many wrong codes" in error:
        body = f"<p>Closed after too many wrong codes: {escape(error)}. Issue a new code.</p>"
    elif "expired" in error:
        body = "<p>Expired: the code no longer works. Issue a new one.</p>"
    else:
        body = (f"<p>Stopped: {escape(error or 'the enrollment ended without a result')}. The code no longer works."
                "</p>")
    body += f'<p><a href="/jobs/{escape(job_id)}">Its job</a> · <a href="/machines">Machines</a></p>'
    return 200, pages.layout("Enrollment", body, user=user, csrf=csrf, current="/machines")


def save_address(install, user, form):
    """(job id, errors): SYNEDARA_LAN_URL checked as configure checks it, then set by a configure job."""
    url = form.get("lan_url", "").strip()
    try:
        core_settings.validate({**install.settings(), "SYNEDARA_LAN_URL": url}, install.banks())
        if not url:
            raise SynedaraError("SYNEDARA_LAN_URL: give the address machines use, e.g. http://server.lan:8750")
    except SynedaraError as e:
        return None, {"lan_url": str(e)}
    return jobs.start(install, {"command": ["configure"], "options": {
        "set": [f"SYNEDARA_LAN_URL={url}"], "leave_bank_diff": True}}, user=user), {}
