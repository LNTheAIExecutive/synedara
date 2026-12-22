"""Registry of client machines (guide 6.6): `<runtime>/clients.json` (0600).

Enrollment records each machine: its host name and agents (sent by the client), the plugin version handed
over, the time and the peer address. After installing, synedara-client sends the agents it connected
(`X-Synedara-Agents`, e.g. what `all` detected) with its authenticated check; they replace the recorded ones.
Last seen and the plugin version a machine actually runs come from the
LAN listener's access log: the plugin sends `User-Agent: hindsight-coding-agents/<version>`
(src/core/hindsight.ts:29, 423 at plugin 0.8.8). Entries are matched by peer address. Caddy logs the
`Authorization` header as REDACTED unless `log_credentials` is set (Caddy documentation, global options,
`log_credentials`; verified on the pinned caddy:2.11.6), so the access log holds no credentials.
"""
import json
import re
from datetime import datetime, timezone

from .stack import GATEWAY
from .util import SynedaraError, write_text_atomic

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PLUGIN_AGENT = re.compile(r"^hindsight-coding-agents/(\S+)$")


def clean_host(value):
    return value if value and NAME.match(value) else None


def clean_agents(value):
    agents = [a.strip() for a in (value or "").split(",") if a.strip()]
    return [a for a in agents if NAME.match(a)][:32]


def load(install):
    path = install.runtime / "clients.json"
    if not path.exists():
        return {}
    try:
        registry = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise SynedaraError(f"{path} cannot be read ({e}); move it aside: machines are recorded again when they "
                            "next enroll")
    if not isinstance(registry, dict):
        raise SynedaraError(f"{path} does not hold a JSON object")
    return registry


def save(install, registry):
    write_text_atomic(install.runtime / "clients.json", json.dumps(registry, indent=2, sort_keys=True) + "\n", 0o600)


def record(install, host, agents, plugin_version, peer):
    registry = load(install)
    key = host or f"unnamed@{peer}"
    entry = registry.get(key, {})
    entry.update({"host": host, "agents": agents, "plugin_version": plugin_version, "peer": peer,
                  "enrolled_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    entry.pop("confirmed_at", None)  # a new enrollment is confirmed by its own install
    registry[key] = entry
    save(install, registry)
    return key


def confirmed(entry):
    """True once the machine reported a finished install (synedara-client's authenticated check after
    verifying) or its plugin called the server, after it enrolled. Handing out the credentials alone is not."""
    enrolled = entry.get("enrolled_at") or ""
    return any(stamp and stamp >= enrolled for stamp in (entry.get("confirmed_at"), entry.get("last_seen")))


def sightings(log_text):
    """{peer address: (last unix time, plugin version)} from the gateway's JSON access log lines."""
    seen = {}
    for line in log_text.splitlines():
        if '"http.log.access' not in line:
            continue
        try:
            entry = json.loads(line[line.index("{"):])
        except ValueError:
            continue
        request = entry.get("request") or {}
        agent = ((request.get("headers") or {}).get("User-Agent") or [""])[0]
        match = PLUGIN_AGENT.match(agent)
        peer = request.get("client_ip") or request.get("remote_ip")
        if not match or not peer:
            continue
        ts = float(entry.get("ts") or 0)
        if peer not in seen or ts >= seen[peer][0]:
            seen[peer] = (ts, match.group(1))
    return seen


def agent_reports(log_text):
    """{peer address: (last unix time, [agents])} from synedara-client's authenticated check after an install:
    only a call the server accepted (status 200 on the bank list) counts, so the token was valid."""
    reports = {}
    for line in log_text.splitlines():
        if '"http.log.access' not in line or "X-Synedara-Agents" not in line:
            continue
        try:
            entry = json.loads(line[line.index("{"):])
        except ValueError:
            continue
        request = entry.get("request") or {}
        value = ((request.get("headers") or {}).get("X-Synedara-Agents") or [""])[0]
        peer = request.get("client_ip") or request.get("remote_ip")
        path = (request.get("uri") or "").split("?")[0]
        agents = clean_agents(value)
        if entry.get("status") != 200 or path != "/v1/default/banks" or not peer or not agents:
            continue
        ts = float(entry.get("ts") or 0)
        if peer not in reports or ts >= reports[peer][0]:
            reports[peer] = (ts, agents)
    return reports


def refresh(install, runner, write=True):
    """Update last seen and the running plugin version from the access log; returns the registry. Raises when
    the log cannot be read; the caller then shows the registry as recorded. `write=False`: only read (a page
    view never writes the registry an enrollment may be writing)."""
    registry = load(install)
    if not registry:
        return registry
    # Only since the oldest time still needed: each machine's last sighting, or its enrollment if never seen.
    since = min(entry.get("last_seen") or entry.get("enrolled_at") or "" for entry in registry.values())
    logs = runner.run(["docker", "logs", *(["--since", since] if since else []), GATEWAY], check=False, timeout=120)
    if logs.returncode != 0:
        detail = ((logs.stderr or logs.stdout or "").strip().splitlines() or [""])[-1]
        raise SynedaraError(f"cannot read the gateway access log (docker logs exit {logs.returncode}: {detail})")
    text = (logs.stdout or "") + "\n" + (logs.stderr or "")
    seen, reports = sightings(text), agent_reports(text)
    changed = False
    for entry in registry.values():
        report = reports.get(entry.get("peer"))
        if report:
            reported_at = datetime.fromtimestamp(report[0], timezone.utc).isoformat(timespec="seconds")
            if reported_at >= (entry.get("agents_reported_at") or entry.get("enrolled_at") or "") \
                    and entry.get("agents") != report[1]:
                entry.update(agents=report[1], agents_reported_at=reported_at)
                changed = True
            if reported_at >= (entry.get("enrolled_at") or "") and reported_at > (entry.get("confirmed_at") or ""):
                entry["confirmed_at"] = reported_at
                changed = True
        hit = seen.get(entry.get("peer"))
        if not hit:
            continue
        last_seen = datetime.fromtimestamp(hit[0], timezone.utc).isoformat(timespec="seconds")
        if last_seen > (entry.get("last_seen") or ""):
            entry.update(last_seen=last_seen, running_version=hit[1])
            changed = True
    if changed and write:
        save(install, registry)
    return registry


def version_of(entry):
    return entry.get("running_version") or entry.get("plugin_version")
