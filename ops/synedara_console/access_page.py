"""The Access page (guide Phase 7.8): local or online, the values online needs checked as `configure` checks
them, the web assistants trusted to register themselves, the OAuth user's password, and the step left outside
the server once online. Every change is a `configure` job after a confirmation; it leaves banks the admin UI
changed as they are (`--leave-bank-diff`). The Console itself is never on the public listener.
"""
import os
import secrets
from html import escape

from synedara_cli import settings as core_settings
from synedara_cli.util import SynedaraError, write_env
from . import auth, jobs, pages, wizard

HINTS = {
    "mcp_hostname": "The public host name web assistants reach the memory tools at, e.g. mcp.example.com.",
    "auth_hostname": "The public host name of the sign-in service, another than the MCP host name.",
    "mcp_url": "https:// and the MCP host name, without a path.",
    "auth_url": "https:// and the sign-in host name, without a path.",
    "auth_admin_url": "Where you open the sign-in service's admin console on the LAN, e.g. http://server:8752.",
    "default_bank": "The bank web assistants write to when they name none; it must be on the list.",
    "trusted_hosts": "Comma-separated host names of the web assistants allowed to register themselves (their "
                     "redirect hosts, e.g. claude.ai). Empty: none can; a removed host can no longer register.",
}
KEYS = ["SYNEDARA_ACCESS"] + [key for _, key, _ in wizard.ONLINE_FIELDS]


server_name, outside_target = wizard.server_name, wizard.outside_target  # shared with the wizard's summary


def outside_step(settings):
    target = outside_target(settings)
    return ("<section><h2>Outside this server</h2><p>Point your reverse proxy or tunnel for both public addresses at the "
            f"public listener, <code>{escape(target)}</code>:</p><ul>"
            f"<li><code>{escape(settings.get('SYNEDARA_MCP_URL', ''))}</code> → <code>{escape(target)}</code></li>"
            f"<li><code>{escape(settings.get('SYNEDARA_AUTH_URL', ''))}</code> → <code>{escape(target)}</code></li>"
            "</ul><p>It must terminate HTTPS and keep the Host header. The Console is never on this listener.</p>"
            "</section>")


def page(user, csrf, install, values=None, errors=None, password_errors=None):
    settings = install.settings()
    online = settings.get("SYNEDARA_ACCESS") == "online"
    # what the last finished install or configure applied (older installs did not record it: as chosen)
    applied = install.state().get("access_applied", settings.get("SYNEDARA_ACCESS"))
    current = values or {"access": settings.get("SYNEDARA_ACCESS", "local"),
                         **{field: settings.get(key, "") for field, key, _ in wizard.ONLINE_FIELDS},
                         **wizard.proxy_current(settings)}
    errors, password_errors = errors or {}, password_errors or {}
    banks = [("", "(choose a bank)")] + [(b["id"], b["id"]) for b in install.banks()]
    fields = ""
    for field, key, label in wizard.ONLINE_FIELDS:
        if field == "default_bank":
            fields += pages.select(field, label, banks, current.get(field, ""), error=errors.get(field),
                                   hint=HINTS[field])
        else:
            fields += pages.field(field, label, value=current.get(field, ""), error=errors.get(field),
                                  hint=HINTS[field])
    form = (f'<form method="post" action="/access" novalidate>{pages.hidden(csrf)}'
            + pages.select("access", "Access", [("local", "local: LAN only"),
                                                ("online", "online: also web assistants over the internet")],
                           current.get("access", "local"), error=errors.get("access"))
            + "<fieldset><legend>Online access only</legend>" + fields + "</fieldset>"
            + wizard.proxy_fields(current, errors)
            + '<button type="submit">Review the change</button></form>')
    password = ""
    if online:
        password = ("<section><h2>Change OAuth user password</h2><p>The password of the sign-in user web assistants log in "
                    "as. Assistants signed in with the old one must sign in again.</p>"
                    f'<form method="post" action="/access/password" novalidate>{pages.hidden(csrf)}'
                    + pages.field("password", "New password", kind="password", error=password_errors.get("password"),
                                  autocomplete="new-password", hint=f"At least {auth.MIN_PASSWORD} characters.")
                    + pages.field("password2", "New password again", kind="password",
                                  error=password_errors.get("password2"), autocomplete="new-password")
                    + pages.checkbox("confirm", "Change it now", error=password_errors.get("confirm"))
                    + '<button type="submit">Change the password</button></form></section>')
    logins = ("<section><h2>Admin UI key</h2><p>Admin UI key: <strong>"
              + ("set" if install.secrets().get("SYNEDARA_ADMIN_UI_KEY") else "not set") + "</strong>. You type it to "
              "sign in to Hindsight's admin UI; it is never shown. A new key ends the admin UI's open sessions.</p>"
              f'<form method="post" action="/access/admin-key" novalidate>{pages.hidden(csrf)}'
              + pages.field("admin_ui_key", "New admin UI key", kind="password",
                            error=password_errors.get("admin_ui_key"), autocomplete="new-password",
                            hint="At least 12 characters, no spaces.")
              + pages.field("admin_ui_key2", "New admin UI key again", kind="password",
                            error=password_errors.get("admin_ui_key2"), autocomplete="new-password")
              + pages.checkbox("confirm_admin_key", "Change it now", error=password_errors.get("confirm_admin_key"))
              + '<button type="submit">Change the admin UI key</button></form></section>'
              "<section><h2>Import client keys</h2><p>For an install this one replaces: its tenant API key and MCP token, so "
              "the machines enrolled with them keep working. Machines enrolled here must then connect again.</p>"
              f'<form method="post" action="/access/client-keys" novalidate>{pages.hidden(csrf)}'
              + pages.field("import_tenant_key", "Tenant API key of the old install", kind="password",
                            error=password_errors.get("import_tenant_key"))
              + pages.field("import_mcp_token", "MCP token of the old install", kind="password",
                            error=password_errors.get("import_mcp_token"))
              + pages.checkbox("confirm_client_keys", "Import them now", error=password_errors.get("confirm_client_keys"))
              + '<button type="submit">Import the keys</button></form></section>')
    state = f"<p>Access now: <strong>{escape(applied or 'local')}</strong>.</p>"
    if online and applied != "online":
        state += ("<p class=\"error\">Online is chosen but not applied yet: the last configure did not finish with "
                  "it. Apply it again (the job page of the last change says what stopped it).</p>")
    body = state + (outside_step(settings) if online and applied == "online" else "") + form + password + logins
    return pages.layout("Access", body, user=user, csrf=csrf, errors={**errors, **password_errors},
                        current="/access")


def check(form, install):
    """(set assignments, change lines, values, errors) for the access form."""
    values = {"access": form.get("access", "local")}
    values.update({field: form.get(field, "").strip() for field, _, _ in wizard.ONLINE_FIELDS})
    values["trusted_hosts"] = hosts_list(values["trusted_hosts"])
    current = install.settings()
    current = {**current, "SYNEDARA_DCR_TRUSTED_HOSTS": hosts_list(current.get("SYNEDARA_DCR_TRUSTED_HOSTS", ""))}
    # a form without the proxy choice (an older page) keeps the current bind
    values.update(wizard.proxy_form(form) if "proxy_where" in form else wizard.proxy_current(current))
    chosen = {"SYNEDARA_ACCESS": values["access"]}
    if values["access"] == "online":
        chosen.update({key: values[field] for field, key, _ in wizard.ONLINE_FIELDS})
        if "proxy_where" in form:
            chosen.update(wizard.proxy_settings(values))
        chosen = core_settings.without_trailing_slash(chosen)  # as configure saves them: a slash is no change
    try:
        core_settings.validate({**current, **chosen}, install.banks())
    except SynedaraError as e:
        return None, None, values, {wizard.field_of(str(e)): str(e)}
    problem = wizard.proxy_problem(values) if values["access"] == "online" else None
    if problem:
        return None, None, values, {problem[0]: problem[1]}
    changed = {k: v for k, v in chosen.items() if current.get(k, "") != v}
    lines = [f"{k}: {current.get(k) or '(none)'} -> {v or '(none)'}" for k, v in changed.items()]
    if values["access"] == "online" and current.get("SYNEDARA_ACCESS") != "online":
        lines.append("the sign-in and MCP services are started; the public and sign-in admin ports are checked as "
                     "free first")
    if values["access"] == "local" and current.get("SYNEDARA_ACCESS") == "online":
        lines.append("the sign-in and MCP services are removed; their data is kept")
    return [f"{k}={v}" for k, v in changed.items()], lines, values, {}


def hosts_list(text):
    """Comma-separated host names, spaces and empty items (a trailing comma) dropped."""
    return ",".join(h.strip() for h in text.split(",") if h.strip())


def confirm(user, csrf, assignments, lines):
    return pages.confirm_page(user, csrf, "Apply this access change?", lines or ["No changes."],
                              {"command": ["configure"], "options": {"set": assignments, "leave_bank_diff": True}},
                              [], cancel=None)


def start_secrets_change(install, user, secrets_):
    """The new values in a 0600 secrets file (deleted when the job ends), then configure, which applies them: the
    engine is recreated for a new admin UI key or client key, the realm user gets a new password, the MCP edge
    restarts for a new token (lifecycle.cmd_configure)."""
    folder = auth.folder(install) / f"access-input-{secrets.token_hex(16)}"
    folder.mkdir(mode=0o700)
    os.chmod(folder, 0o700)
    write_env(folder / "secrets.env", secrets_, header="From the Access page. Never print it.")
    return jobs.start(install, {"command": ["configure"], "options": {
        "secrets_file": str(folder / "secrets.env"), "leave_bank_diff": True}}, user=user, cleanup=[folder])


def typed_twice(form, field, second, minimum, spaces, errors):
    value = form.get(field, "")
    problem = core_settings.typed_secret_problem(value, minimum=minimum, spaces=spaces)
    if problem:
        errors[field] = problem
    elif value != form.get(second, ""):
        errors[second] = "The two entries differ."
    return value


def change_password(install, user, form):
    """(job id, errors): the OAuth user's new password, set in the realm by configure."""
    errors = {}
    if install.settings().get("SYNEDARA_ACCESS") != "online":
        raise SynedaraError("There is no OAuth user at access=local: switch to online first.")
    password = typed_twice(form, "password", "password2", auth.MIN_PASSWORD, True, errors)
    if form.get("confirm") != "yes":
        errors["confirm"] = "Confirm the change."
    if errors:
        return None, errors
    return start_secrets_change(install, user, {"SYNEDARA_MCP_OAUTH_USER_PASSWORD": password}), {}


def change_admin_key(install, user, form):
    """(job id, errors): the admin UI key the operator chose (SYN-48), never shown again."""
    errors = {}
    key = typed_twice(form, "admin_ui_key", "admin_ui_key2", 12, False, errors)
    if form.get("confirm_admin_key") != "yes":
        errors["confirm_admin_key"] = "Confirm the change."
    if errors:
        return None, errors
    return start_secrets_change(install, user, {"SYNEDARA_ADMIN_UI_KEY": key}), {}


def import_client_keys(install, user, form):
    """(job id, errors): the tenant key and MCP token of an install this one replaces, so machines enrolled with
    them keep working (guide §6.1)."""
    errors, given = {}, {}
    for field, key in (("import_tenant_key", "SYNEDARA_TENANT_API_KEY"), ("import_mcp_token", "SYNEDARA_MCP_TOKEN")):
        value = form.get(field, "")
        if value:
            problem = core_settings.typed_secret_problem(value, spaces=False)
            if problem:
                errors[field] = problem
            else:
                given[key] = value
    if not given and not errors:
        errors["import_tenant_key"] = "Give the tenant API key, the MCP token, or both."
    if form.get("confirm_client_keys") != "yes":
        errors["confirm_client_keys"] = "Confirm the import: machines enrolled with the current keys must connect again."
    if errors:
        return None, errors
    return start_secrets_change(install, user, given), {}
