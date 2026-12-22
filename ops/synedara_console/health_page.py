"""The Console's home page (guide Phase 7.10): the services and their health, the versions, the banks; the last
check and guard with their findings; running them; accepting reported bank differences line by line; the
schedule; stopping and starting the stack. What check and guard test is theirs; this page shows and runs them.
The LLM watch's open alerts are a banner at the top, with the Slack webhook they are sent to (guide Phase 8).
"""
import hashlib
import json
import secrets
from datetime import datetime
from html import escape

from synedara_cli import alerts, cron, settings as core_settings
from synedara_cli.api import Api
from synedara_cli.operations import plugin_version
from synedara_cli.settings import REPO
from synedara_cli.stack import Stack
from synedara_cli.util import Runner, SynedaraError, write_text_atomic
from . import auth, jobs, pages

GROUPS = (("FAIL", "Fail"), ("WARNING", "Warning"), ("INFO", "Information"), ("OK", "OK"))
SCHEDULE_FIELDS = (("guard", "SYNEDARA_SCHEDULE_GUARD", "Guard runs at (cron, this server's local time)"),
                   ("check", "SYNEDARA_SCHEDULE_CHECK", "Check runs at (cron, this server's local time)"),
                   ("nightly", "SYNEDARA_GUARD_NIGHTLY_CRON",
                    "Knowledge pages refresh nightly at (cron, UTC: the engine's clock)"),
                   ("window", "SYNEDARA_GUARD_RESET_WINDOW_MINUTES", "Refresh window (minutes)"),
                   ("watch", "SYNEDARA_SCHEDULE_WATCH", "LLM watch runs at (cron, this server's local time)"))
ENGINE_TIMEOUT = 5  # a page view waits this long for the engine at most
STATE_TONES = {"running": "ok", "exited": "bad", "dead": "bad"}  # `docker compose ps`: every other state is in between
HEALTH_TONES = {"healthy": "ok", "unhealthy": "bad"}


def parse_ps(text):
    """`docker compose ps --format json`: one object per line, or (older Compose) one array."""
    text = text.strip()
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def services(install):
    """`docker compose ps` rows: Name, State, Health."""
    return parse_ps(Stack(install, Runner()).compose(install.settings(), "ps", "--all", "--format", "json",
                                                     timeout=20).stdout)


def engine_version(install):
    base = Api.for_install(install)
    return Api(base.base, base.token, timeout=ENGINE_TIMEOUT).version().get("api_version", "?")


def plugin(install):
    try:
        return plugin_version()
    except (OSError, ValueError, KeyError) as e:
        return f"unknown ({e})"


def last(install, name):
    try:
        return json.loads((install.runtime / name).read_text())
    except (FileNotFoundError, ValueError):
        return None


def line_key(line):
    return "accept-" + hashlib.sha256(line.encode()).hexdigest()[:16]


def findings_section(title, record, action):
    if record is None:
        body = "<p>It has not run yet.</p>"
    else:
        outcome = pages.badge("failed", "bad") if record.get("failed") else pages.badge("passed", "ok")
        body = f"<p>{outcome} {escape(record.get('time', '?'))}</p>"
        for level, label in GROUPS:
            items = [f["message"] for f in record.get("findings") or [] if f.get("level") == level]
            if items:
                body += (f'<div class="finding {level.lower()}"><h3>{label}</h3><ul>'
                         + "".join(f"<li>{escape(m)}</li>" for m in items) + "</ul></div>")
    return f"<section><h2>{escape(title)}</h2>{body}{action}</section>"


def alerts_banner(install, state):
    """Every open LLM alert, whether they reach Slack, a failed Slack delivery and a failed watch run, above
    everything else."""
    items = "".join(
        f"<li><strong>{escape(a.get('member', '?'))}</strong>: {escape(a.get('title', '?'))} "
        f"({escape(alerts.KIND_LABELS.get(a.get('kind'), '?'))}), "
        f"since {escape(a.get('since', '?'))}.<br>Error: {escape(a.get('error') or '')}<br>Fix: {escape(a.get('fix') or '')}"
        "</li>" for _, a in sorted((state.get("alerts") or {}).items()))
    problems = "".join(f"<p>{escape(problem)}</p>" for problem in alerts.delivery_problems(install, state))
    if items and not install.secrets().get(core_settings.WEBHOOK_KEY):
        problems += "<p>No Slack webhook is set: these alerts are shown only here and in the watch log.</p>"
    if state.get("error"):
        problems += f"<p>The last LLM watch failed: {escape(state['error'])}</p>"
    if not items and not problems:
        return ""
    heading = "<h2>LLM alerts open</h2>" if items else "<h2>LLM watch problem</h2>"
    return (f'<section class="alerts-banner" role="alert">{heading}'
            + (f"<ul>{items}</ul>" if items else "") + problems + "</section>")


def alerts_section(install, state, csrf, errors):
    try:
        hook = bool(install.secrets().get(core_settings.WEBHOOK_KEY))
    except SynedaraError as e:
        return f'<section><h2>LLM alerts</h2><p class="error">The Slack webhook state is not readable: {escape(str(e))}</p></section>'

    last = state.get("last_run")
    seen = (f"Last LLM watch: {escape(last)}" + (f" ({escape(state['note'])})" if state.get("note") else "") + ". "
            if last else "The LLM watch has not run yet (it runs from the schedule). ")
    open_count = len(state.get("alerts") or {})
    seen += "No LLM alert is open." if not open_count else f"{open_count} LLM alert(s) open: see the top of the page."
    reach = ("Opened and cleared alerts are sent to Slack." if hook else
             "Without a webhook, alerts are shown only on this page and in the watch log.")

    def button(path, text, kind):
        return (f'<form method="post" action="/health/{path}">{pages.hidden(csrf)}<button type="submit" '
                f'class="{kind}">{escape(text)}</button></form>')
    form = (f'<form method="post" action="/health/slack" novalidate>{pages.hidden(csrf)}'
            + pages.field("webhook", "Slack incoming-webhook URL" + (" (replaces the one set)" if hook else ""),
                          kind="password", error=errors.get("webhook"), autocomplete="off",
                          hint="Create an incoming webhook for the channel in Slack and paste its address. It is kept "
                               "on the server and never shown again.")
            + '<button type="submit">Save the Slack webhook</button></form>')
    return (f"<section><h2>LLM alerts</h2><p>{seen}</p><p>Slack webhook: <strong>{'set' if hook else 'not set'}"
            f"</strong>. {reach}</p>{form}"
            + ('<div class="actions">' + button("slack-test", "Send a test message", "secondary")
               + button("slack-remove", "Remove the Slack webhook", "danger") + "</div>" if hook else "") + "</section>")


def page(user, csrf, install, values=None, errors=None):
    values, errors = values or {}, errors or {}
    settings = install.settings()
    try:
        watch_state = alerts.load(install)
    except SynedaraError as e:  # shown, never a broken page
        watch_state = {"error": str(e)}

    def button(path, text, kind="secondary"):
        return (f'<form method="post" action="/health/{path}">{pages.hidden(csrf)}<button type="submit" '
                f'class="{kind}">{escape(text)}</button></form>')
    try:
        rows = "".join(f'<tr><th scope="row">{escape(s.get("Name", "?"))}</th>'
                       f'<td>{pages.badge(s.get("State", "?"), STATE_TONES.get(s.get("State"), "warn"))}</td>'
                       f'<td>{pages.badge(s["Health"], HEALTH_TONES.get(s["Health"], "warn")) if s.get("Health") else ""}'
                       "</td></tr>" for s in services(install))
        rows = rows or '<tr><td colspan="3">No containers: the stack is not created.</td></tr>'
    except (SynedaraError, ValueError, KeyError) as e:  # Docker or its output: shown, never a broken page
        rows = f'<tr><td colspan="3" class="error">Services not read: {escape(str(e))}</td></tr>'
    try:
        engine = escape(engine_version(install))
    except (SynedaraError, KeyError, ValueError) as e:
        engine = f'<span class="error">not reachable ({escape(str(e))})</span>'
    banks = install.banks()
    facts = "".join(f"<div><dt>{escape(name)}</dt><dd>{value}</dd></div>" for name, value in (
        ("Access", escape(settings.get("SYNEDARA_ACCESS", "?"))), ("AI", escape(settings.get("SYNEDARA_AI", "?"))),
        ("Synedara", escape((REPO / "VERSION").read_text().strip())), ("Engine", engine),
        ("Plugin", escape(plugin(install))),
        ("Banks", f"{len(banks)}<small>{escape(', '.join(b['id'] for b in banks))}</small>")))
    status = (f'<dl class="facts">{facts}</dl>'
              "<section><h2>Services</h2><div class=\"table\"><table><caption>The stack</caption><thead><tr>"
              '<th scope="col">Service</th>'
              f'<th scope="col">State</th><th scope="col">Health</th></tr></thead><tbody>{rows}</tbody></table></div>'
              '<div class="actions">' + button("start", "Start the stack") + button("stop", "Stop the stack", "danger")
              + "</div></section>")
    check = last(install, "last-check.json")
    differences = (check or {}).get("differences") or []
    accept = ""
    if differences:
        boxes = "".join(pages.checkbox(line_key(d["line"]), d["line"], checked=d.get("accepted")) for d in differences)
        accept = ("<h3>Bank differences</h3><p>Ticked: accepted (reported as information, not a failure) until the banks "
                  "file changes. Applying the banks file, or keeping the live values on the Banks page, removes "
                  f'them instead.</p><form method="post" action="/health/accept">{pages.hidden(csrf)}{boxes}'
                  '<button type="submit" class="secondary">Save the accepted differences</button></form>')

    def run(path, text):
        return f'<div class="actions">{button(path, text)}</div>'
    checks = (findings_section("Last check", check, run("run-check", "Run check now") + accept)
              + findings_section("Last guard", last(install, "last-guard.json"), run("run-guard", "Run guard now")))
    now = datetime.now()
    upcoming = ""
    for key, label in (("SYNEDARA_SCHEDULE_GUARD", "guard"), ("SYNEDARA_SCHEDULE_CHECK", "check"),
                       ("SYNEDARA_SCHEDULE_WATCH", "LLM watch")):
        try:
            times = ", ".join(t.strftime("%Y-%m-%d %H:%M") + (" (skipped by the spring clock change: cron runs it "
                                                               "just after)" if cron.skipped(t) else "")
                              for t in cron.next_runs(settings[key], now, 3))
        except SynedaraError as e:
            times = f"not valid: {e}"
        upcoming += f"<li>{escape(label)}: {escape(times)}</li>"
    on = bool(install.state().get("schedule"))
    fields = "".join(pages.field(field, label, value=values.get(field, settings.get(key, "")), error=errors.get(field))
                     for field, key, label in SCHEDULE_FIELDS)
    schedule = (f"<section><h2>Schedule</h2><p>The daily guard and check, and the LLM watch, are <strong>"
                f"{'on' if on else 'off'}</strong> "
                "in this user's crontab. Next runs, in this server's local time" + ("" if on else ", once turned on")
                + f":</p><ul>{upcoming}</ul>"
                f'<form method="post" action="/health/schedule" id="schedule" novalidate>{pages.hidden(csrf)}{fields}'
                '</form><div class="actions"><button type="submit" form="schedule">Save the schedule</button>'
                + (button("schedule-off", "Turn the schedule off") if on else
                   button("schedule-on", "Turn the schedule on (writes this user's crontab)")) + "</div></section>")
    try:
        banner = alerts_banner(install, watch_state)
    except SynedaraError as e:  # an unreadable secrets file: said, never a broken page
        banner, watch_state = "", {**watch_state, "error": str(e)}
    body = banner + status + checks + alerts_section(install, watch_state, csrf, errors) + schedule
    return pages.layout("Overview", body, user=user, csrf=csrf, errors=errors, current="/")


def run(install, user, command):
    return jobs.start(install, {"command": [command], "options": {}}, user=user)


def accept(install, user, form):
    """`check --accept-diff` with exactly the ticked lines of the last check's differences."""
    differences = (last(install, "last-check.json") or {}).get("differences") or []
    chosen = [d["line"] for d in differences if form.get(line_key(d["line"])) == "yes"]
    source = auth.folder(install) / f"accept-{secrets.token_hex(16)}.txt"
    write_text_atomic(source, "".join(line + "\n" for line in chosen), 0o600)
    return jobs.start(install, {"command": ["check"], "options": {"accept_diff": str(source)}}, user=user,
                      cleanup=[source])


def save_schedule(install, user, form):
    """(assignments, values, errors): the times checked as configure checks them, for `configure --set`."""
    values = {field: form.get(field, "").strip() for field, _, _ in SCHEDULE_FIELDS}
    current = install.settings()
    chosen = {key: values[field] for field, key, _ in SCHEDULE_FIELDS}
    try:
        core_settings.validate({**current, **chosen}, install.banks())
    except SynedaraError as e:
        text = str(e)
        field = next((f for f, key, _ in SCHEDULE_FIELDS if key in text), "guard")
        return None, values, {field: text}
    changed = [f"{k}={v}" for k, v in chosen.items() if current.get(k) != v]
    if not changed:
        return None, values, {"guard": "Nothing changed."}
    return changed, values, {}


def save_webhook(install, user, form):
    """(job id, errors): the URL checked as the CLI checks it, then `alerts slack` with it in a 0600 file."""
    url = form.get("webhook", "").strip()
    try:
        core_settings.check_webhook(url)
    except SynedaraError as e:
        return None, {"webhook": str(e)}
    source = auth.folder(install) / f"slack-{secrets.token_hex(16)}.txt"
    write_text_atomic(source, url + "\n", 0o600)
    return jobs.start(install, {"command": ["alerts", "slack"], "options": {"webhook_file": str(source)}}, user=user,
                      cleanup=[source]), {}


def confirm_webhook_removal(user, csrf):
    return pages.confirm_page(user, csrf, "Remove the Slack webhook?",
                              ["LLM alerts are no longer sent to Slack; they are shown only on this page and in the "
                               "watch log."], {"command": ["alerts", "slack"], "options": {"clear": True}}, [])


def confirm_schedule(user, csrf, changed):
    return pages.confirm_page(user, csrf, "Save the schedule?",
                              changed + ["configure applies it, and starts the stack if it is stopped; the crontab is "
                                         "rewritten when the schedule is on"],
                              {"command": ["configure"], "options": {"set": changed, "leave_bank_diff": True}}, [])


def confirm_schedule_switch(user, csrf, on):
    text = ("Write the daily guard and check, and the LLM watch, into this user's crontab (only lines marked as "
            "Synedara's)." if on else
            "Remove Synedara's lines from this user's crontab; nothing else in it changes.")
    return pages.confirm_page(user, csrf, f"Turn the schedule {'on' if on else 'off'}?", [text],
                              {"command": ["schedule", "install" if on else "remove"], "options": {}}, [])


def confirm_stack(user, csrf, action):
    command, text = (["down"], "Stop the stack: the engine and every service stop (their data is kept).") \
        if action == "stop" else (["up"], "Start the stack: every service starts again.")
    return pages.confirm_page(user, csrf, f"{'Stop' if action == 'stop' else 'Start'} the stack?",
                              [text, "The Synedara Console keeps running either way."],
                              {"command": command, "options": {}}, [])
