"""The Console's pages: server-rendered HTML, one layout, no framework (guide Phase 7.0).

Every page has a skip link, `nav` and `main` landmarks and a title; every input a label; field errors
are tied to their input (aria-describedby) and repeated in a summary (role="alert") at the top.
Everything shown is escaped here, never by the caller.
"""
import json
from html import escape

NAV = (("/", "Overview"), ("/ai", "AI and models"), ("/banks", "Banks"), ("/rules", "Rules"), ("/access", "Access"),
       ("/machines", "Machines"), ("/backups", "Backups"), ("/settings", "Advanced"), ("/jobs", "Jobs"),
       ("/changes", "Change log"))
# The side rail shows NAV in its order, under these headings (None: no heading).
NAV_GROUPS = ((None, ("/",)), ("Memory", ("/ai", "/banks", "/rules")), ("Connections", ("/access", "/machines")),
              ("Maintenance", ("/backups", "/settings")), ("Activity", ("/jobs", "/changes")))
ICONS = ('<link rel="icon" href="/static/favicon.ico" sizes="32x32">'
         '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">')
LOGO = '<img src="/static/synedara-logo-color-{surface}.svg" alt="Synedara" width="2104" height="552">'
TONES = {"ok": "ok", "running": "run"}  # a job's status; every other one is a failure
LEVEL_TONES = {"FAIL": "bad", "WARNING": "warn", "OK": "ok"}


def badge(text, tone=""):
    """A state as a pill: tone is ok, bad, warn, run or empty (neutral)."""
    return f'<span class="badge{" " + tone if tone else ""}">{escape(text)}</span>'


def side_nav(current):
    labels, mark, groups = dict(NAV), ' aria-current="page"', ""
    for index, (heading, hrefs) in enumerate(NAV_GROUPS):
        links = "".join(f'<li><a href="{href}"{mark if href == current else ""}>{escape(labels[href])}</a></li>'
                        for href in hrefs)
        groups += (f'<li><span class="nav-group" id="nav-{index}">{escape(heading)}</span>'
                   f'<ul aria-labelledby="nav-{index}">{links}</ul></li>' if heading else f"<li><ul>{links}</ul></li>")
    return f'<nav aria-label="Console"><ul>{groups}</ul></nav>'


def layout(title, body, *, user=None, csrf=None, errors=None, current=None):
    summary = ""
    if errors:
        items = "".join(f'<li><a href="#{escape(field)}">{escape(text)}</a></li>' for field, text in errors.items())
        summary = (f'<div class="errors" role="alert" tabindex="-1"><h2>Please correct this</h2>'
                   f'<ul>{items}</ul></div>')
    nav, look, surface = "", ' class="plain"', "light"
    if user:
        look, surface = "", "dark"
        nav = (f'{side_nav(current)}<form method="post" action="/logout" class="logout">{hidden(csrf)}'
               f"<p>Signed in as <strong>{escape(user)}</strong></p>"
               f'<button type="submit">Sign out</button></form>')
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{escape(title)} · Synedara Console</title>"
            f'<link rel="stylesheet" href="/static/console.css"><script src="/static/console.js" defer></script>{ICONS}'
            f'</head><body{look}><a class="skip" href="#main">Skip to content</a>'
            f'<header><p class="brand">{LOGO.format(surface=surface)}<small>Console</small></p>{nav}</header>'
            f'<main id="main" tabindex="-1"><h1>{escape(title)}</h1>{summary}{body}</main></body></html>')


def hidden(csrf):
    return f'<input type="hidden" name="csrf" value="{escape(csrf or "")}">'


def field(name, label, *, kind="text", value="", error=None, autocomplete=None, hint=None):
    described = " ".join(x for x in ((f"{name}-hint" if hint else ""), (f"{name}-error" if error else "")) if x)
    attrs = f' aria-describedby="{described}"' if described else ""
    attrs += ' aria-invalid="true"' if error else ""
    attrs += f' autocomplete="{autocomplete}"' if autocomplete else ""
    shown = "" if kind == "password" else escape(value or "")
    return (f'<div class="field"><label for="{name}">{escape(label)}</label>'
            + (f'<p class="hint" id="{name}-hint">{escape(hint)}</p>' if hint else "")
            + (f'<p class="error" id="{name}-error">{escape(error)}</p>' if error else "")
            + f'<input type="{kind}" id="{name}" name="{name}" value="{shown}"{attrs}></div>')


def _described(name, error, hint):
    described = " ".join(x for x in ((f"{name}-hint" if hint else ""), (f"{name}-error" if error else "")) if x)
    attrs = f' aria-describedby="{described}"' if described else ""
    head = ((f'<p class="hint" id="{name}-hint">{escape(hint)}</p>' if hint else "")
            + (f'<p class="error" id="{name}-error">{escape(error)}</p>' if error else ""))
    return attrs + (' aria-invalid="true"' if error else ""), head


def file_field(name, label, *, error=None, hint=None, accept=None):
    attrs, head = _described(name, error, hint)
    attrs += f' accept="{escape(accept)}"' if accept else ""
    return (f'<div class="field"><label for="{name}">{escape(label)}</label>{head}'
            f'<input type="file" id="{name}" name="{name}"{attrs}></div>')


def checkbox(name, label, *, checked=False, error=None, hint=None):
    attrs, head = _described(name, error, hint)
    attrs += " checked" if checked else ""
    return (f'<div class="field checkbox">{head}<input type="checkbox" id="{name}" name="{name}" value="yes"{attrs}>'
            f'<label for="{name}">{escape(label)}</label></div>')


def select(name, label, options, value, *, error=None, hint=None):
    attrs, head = _described(name, error, hint)
    choices = "".join(f'<option value="{escape(v)}"{" selected" if v == value else ""}>{escape(text)}</option>'
                      for v, text in options)
    return (f'<div class="field"><label for="{name}">{escape(label)}</label>{head}'
            f'<select id="{name}" name="{name}"{attrs}>{choices}</select></div>')


def textarea(name, label, value, *, error=None, hint=None, rows=6, readonly=False):
    attrs, head = _described(name, error, hint)
    attrs += " readonly" if readonly else ""
    return (f'<div class="field area"><label for="{name}">{escape(label)}</label>{head}'
            f'<textarea id="{name}" name="{name}" rows="{rows}"{attrs}>{escape(value or "")}</textarea></div>')


def setup_page(csrf, *, reset, values=None, errors=None):
    values, errors = values or {}, errors or {}
    intro = ("Set a new password with the setup code that synedara console reset-password printed."
             if reset else "Create the Console's admin account with the setup code the installer printed.")
    body = (f"<p>{escape(intro)}</p><form method=\"post\" action=\"/setup\" novalidate>{hidden(csrf)}"
            + field("code", "Setup code", value=values.get("code"), error=errors.get("code"),
                    autocomplete="one-time-code", hint="Four groups of five letters and digits.")
            + field("user", "User name", value=values.get("user"), error=errors.get("user"),
                    autocomplete="username")
            + field("password", "Password", kind="password", error=errors.get("password"),
                    autocomplete="new-password", hint="At least 12 characters.")
            + field("password2", "Password again", kind="password", error=errors.get("password2"),
                    autocomplete="new-password")
            + '<button type="submit">Save</button></form>')
    return layout("Set the admin password" if reset else "Create the admin account", body, errors=errors)


def login_page(csrf, *, values=None, errors=None):
    values, errors = values or {}, errors or {}
    body = (f'<form method="post" action="/login" novalidate>{hidden(csrf)}'
            + field("user", "User name", value=values.get("user"), error=errors.get("user"), autocomplete="username")
            + field("password", "Password", kind="password", error=errors.get("password"),
                    autocomplete="current-password")
            + '<button type="submit">Sign in</button></form>'
            + "<p class=\"hint\">Lost the password? On the server, run <code>synedara console reset-password</code>.</p>")
    return layout("Sign in", body, errors=errors)


def _job_row(job):
    words = " ".join(job.get("command") or [])
    return (f'<tr><td><a href="/jobs/{escape(job["id"])}">{escape(job["id"])}</a></td><td>{escape(words)}</td>'
            f'<td>{escape(job.get("user") or "")}</td><td>{escape(job.get("started") or "")}</td>'
            f'<td>{badge(job["status"], TONES.get(job["status"], "bad"))}</td></tr>')


def jobs_page(user, csrf, jobs):
    rows = "".join(_job_row(j) for j in jobs if j) or '<tr><td colspan="5">No jobs yet.</td></tr>'
    body = ('<section><div class="table"><table><caption>Jobs, newest first</caption><thead><tr><th scope="col">Job</th>'
            '<th scope="col">Operation</th><th scope="col">User</th><th scope="col">Started</th>'
            f'<th scope="col">Status</th></tr></thead><tbody>{rows}</tbody></table></div></section>')
    return layout("Jobs", body, user=user, csrf=csrf, current="/jobs")


NEXT_AFTER_INSTALL = ('<section aria-labelledby="next"><h2 id="next">Next step</h2><p>Synedara is installed. Connect '
                      'the machines whose AI tools should share this memory (<a href="/machines">Machines page</a>), '
                      'then check the <a href="/">Overview</a>.</p></section>')
BACK_AFTER_FAILED_INSTALL = ('<section aria-labelledby="next"><h2 id="next">Next step</h2><p>Nothing more was installed '
                             'after the error above. Correct the step it names, then install again from the '
                             '<a href="/wizard/summary">setup summary</a>.</p></section>')


def job_page(user, csrf, job, downloads=(), review=None, review_note=""):
    lines = "\n".join(escape(e.get("text", "")) for e in job["events"] if e.get("event") == "line")
    result = job.get("result") or {}
    error = f'<p class="error">{escape(result["error"])}</p>' if result.get("error") else ""
    findings = "".join(f'<li><span class="level badge {LEVEL_TONES.get(f["level"], "")}">{escape(f["level"])}</span> '
                       f'{escape(f["message"])}</li>' for f in result.get("findings") or [])
    tone = TONES.get(job["status"], "bad")
    body = (f'<p>{escape(" ".join(job.get("command") or []))}, started {escape(job.get("started") or "")} by '
            f'{escape(job.get("user") or "")}.</p>'
            f'<section><p>Status: <strong class="badge {tone}" id="job-status" data-job="{escape(job["id"])}" '
            f'data-count="{job["count"]}" data-output="job-output" aria-live="polite">{escape(job["status"])}</strong>'
            f"</p>{error}"
            + (f'<p><a href="{escape(review)}">Review this change and apply it</a>. {escape(review_note)}</p>'
               if review else "")
            + (f"<h2>Findings</h2><ul>{findings}</ul>" if findings else "")
            + ("<h2>Files</h2><ul>" + "".join(f'<li><a href="/jobs/{escape(job["id"])}/files/{escape(n)}" download>'
                                              f"Download {escape(name)}</a></li>" for n, name in downloads) + "</ul>"
               if downloads else "")
            + "</section>"
            + (NEXT_AFTER_INSTALL if job.get("command") == ["install"] and job["status"] == "ok" else "")
            + (BACK_AFTER_FAILED_INSTALL if job.get("command") == ["install"] and job["status"] not in ("ok", "running")
               else "")
            + f'<section><h2>Output</h2><pre class="log" id="job-output" aria-live="polite">{lines}</pre>'
            + ('<p class="noscript">This page shows the latest state when reloaded.</p>'
               if job["status"] == "running" else "") + "</section>")
    return layout(f"Job {job['id']}", body, user=user, csrf=csrf, current="/jobs")


def job_progress(job, label, done_text=""):
    """A job's progress on the page that started it (console.js polls a running one and reloads the page when it
    ends); a finished job shows its outcome and its output. Its output lines never hold a secret (the jobs' own
    rule). Ids carry the job id, so two jobs can show on one page."""
    if job is None:
        return ""
    result = job.get("result") or {}
    lines = "\n".join(escape(e.get("text", "")) for e in job["events"] if e.get("event") == "line")
    job_id = escape(job["id"])
    if job["status"] == "running":
        return (f'<section class="progress" aria-labelledby="progress-{job_id}"><h2 id="progress-{job_id}">'
                f'{escape(label)}</h2><p>Status: <strong id="job-status-{job_id}" data-job="{job_id}" '
                f'data-count="{job["count"]}" data-output="job-output-{job_id}" aria-live="polite">running</strong> '
                f'(started {escape(job.get("started") or "")})</p><pre class="log" id="job-output-{job_id}" aria-live="polite">'
                f'{lines}</pre><p class="noscript">Reload the page to see the latest state.</p></section>')
    output = f'<pre class="log">{lines}</pre>' if lines else ""
    if job["status"] == "ok":
        return (f'<section class="progress"><p class="ok" role="status">{escape(label)}: done. {escape(done_text)}'
                f"</p>{output}</section>") if done_text or output else ""
    error = result.get("error") or "it ended without a result"
    return (f'<section class="progress"><p class="error" role="alert">{escape(label)}: {escape(job["status"])}: '
            f'{escape(error)} (<a href="/jobs/{job_id}">its job</a>)</p>{output}</section>')


def outcome(text):
    """A change's outcome: ok and failed as states, anything else as written."""
    return badge(text, {"ok": "ok", "failed": "bad"}[text]) if text in ("ok", "failed") else escape(text)


def changes_page(user, csrf, entries):
    rows = "".join(
        f'<tr><td>{escape(e.get("time", ""))}</td><td>{escape(e.get("user", ""))}</td>'
        f'<td>{escape(e.get("source", ""))}</td><td>{escape(e.get("action", ""))}</td>'
        f'<td>{escape(", ".join(map(str, e.get("target") or [])))}</td><td>{outcome(e.get("outcome", ""))}</td>'
        f'<td>{escape(", ".join(map(str, e.get("changed") or [])))}</td></tr>' for e in entries) \
        or '<tr><td colspan="7">No changes recorded yet.</td></tr>'
    body = ('<section><div class="table"><table><caption>Changes, newest first</caption><thead><tr>'
            '<th scope="col">Time</th><th scope="col">User</th><th scope="col">Source</th><th scope="col">Operation</th>'
            '<th scope="col">Target</th><th scope="col">Outcome</th><th scope="col">Changed</th></tr></thead>'
            f"<tbody>{rows}</tbody></table></div></section>")
    return layout("Change log", body, user=user, csrf=csrf, current="/changes")


def confirm_page(user, csrf, title, changes, request, keys, action="/jobs", fields=None, cancel=None, note=None):
    """The confirmation step (guide 7.2): what the operation will change, then a form that repeats the request
    with its confirmation keys. `request` is the operations core's request; nothing runs until it is sent. A page
    whose change holds a credential keeps it on the server and posts to its own `action` instead. `note` leads."""
    items = "".join(f"<li>{escape(line)}</li>" for line in changes) or "<li>No changes.</li>"
    confirmed = json.dumps({**request, "confirm": sorted(set(request.get("confirm") or []) | set(keys))})
    carried = (f'<input type="hidden" name="request" value="{escape(confirmed)}">' if action == "/jobs" else "")
    carried += "".join(f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">' for k, v in (fields or {}).items())
    back = (f'<form method="post" action="{escape(cancel)}">{hidden(csrf)}<button type="submit" class="secondary">'
            "Cancel</button></form>" if cancel else '<a class="button secondary" href="/">Cancel</a>')
    body = ((f"<p>{escape(note)}</p>" if note else "")
            + f'<section><h2 id="changes-heading">What will change</h2><ul aria-labelledby="changes-heading">{items}</ul>'
            f'<div class="actions"><form method="post" action="{escape(action)}">{hidden(csrf)}{carried}'
            f'<button type="submit">Apply</button></form>{back}</div></section>')
    return layout(title, body, user=user, csrf=csrf)


def message_page(title, text, *, user=None, csrf=None):
    return layout(title, f"<p>{escape(text)}</p>", user=user, csrf=csrf)
