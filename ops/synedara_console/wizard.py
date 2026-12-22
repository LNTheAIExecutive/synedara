"""The setup wizard (guide Phase 7.3): after a bare install, every decision in the browser, step by step.

Each step is checked with the operations core's own functions, so the wizard and the CLI refuse the same
things with the same words. Values are kept in <runtime>/console/wizard.json and secrets (the LLM credential,
further LLM settings, a Codex login) in wizard-secrets.json (both 0600); a secret is never shown again.
Nothing is written to the install until the summary is applied: then the inputs are written to
<runtime>/console/wizard-input/ (0600) and `install` runs as a job with them.
"""
import ipaddress
import json
import os
import shutil
import socket
import threading
from html import escape
from urllib.parse import urlsplit

from synedara_cli import instructions, llm, schedule, settings as core_settings
from synedara_cli.realm import MCP_USER
from synedara_cli.util import SynedaraError, write_env, write_text_atomic
from . import auth, banks_page, engine_facts, jobs, llm_entries, pages

STEPS = (("address", "Server address"), ("ai", "AI and models"), ("banks", "Banks"), ("rules", "Agent rules"),
         ("access", "Access"), ("schedules", "Schedules"), ("summary", "Summary"))
NAMES = [name for name, _ in STEPS]
SET = "<set>"
ONLINE_FIELDS = (("mcp_hostname", "SYNEDARA_MCP_HOSTNAME", "MCP host name (web assistants)"),
                 ("auth_hostname", "SYNEDARA_AUTH_HOSTNAME", "Sign-in host name"),
                 ("mcp_url", "SYNEDARA_MCP_URL", "MCP public URL"),
                 ("auth_url", "SYNEDARA_AUTH_URL", "Sign-in public URL"),
                 ("auth_admin_url", "SYNEDARA_AUTH_ADMIN_URL", "Keycloak admin console URL (LAN)"),
                 ("default_bank", "SYNEDARA_MCP_DEFAULT_BANK", "Default bank for web assistants"),
                 ("trusted_hosts", "SYNEDARA_DCR_TRUSTED_HOSTS", "Web assistant hosts allowed to register"))


# Where the public listener binds follows where the operator's proxy or tunnel runs (online only).
PROXY_FIELDS = (("public_bind", "SYNEDARA_PUBLIC_BIND"), ("proxy_address", "SYNEDARA_PUBLIC_TRUSTED_PROXIES"))
PROXY_CHOICES = (("this", "on this server"),
                 ("other", "on another host (for example Nginx Proxy Manager, or a tunnel connector)"))


def field_of(text, default="access"):
    """The online field an error of settings.validate is about: the one setting it names (several named: the
    access choice itself)."""
    named = [field for field, key, _ in ONLINE_FIELDS if key in text]
    named += [field for field, key in PROXY_FIELDS if key in text]
    return named[0] if len(named) == 1 else default


def proxy_form(form):
    """The proxy fields as posted."""
    return {"proxy_where": form.get("proxy_where", "this"), "public_bind": form.get("public_bind", "").strip(),
            "proxy_address": form.get("proxy_address", "").strip()}


def proxy_current(settings):
    """The proxy fields as the settings hold them: a bind other than loopback means a proxy on another host."""
    bind = settings.get("SYNEDARA_PUBLIC_BIND", "127.0.0.1")
    proxies = settings.get("SYNEDARA_PUBLIC_TRUSTED_PROXIES", "private_ranges")
    other = bind != "127.0.0.1"
    return {"proxy_where": "other" if other else "this", "public_bind": bind if other else "",
            "proxy_address": "" if proxies == "private_ranges" else proxies}


def proxy_settings(values):
    """SYNEDARA_PUBLIC_BIND and the trusted proxies for where the proxy runs."""
    if values.get("proxy_where") == "other":
        return {"SYNEDARA_PUBLIC_BIND": values.get("public_bind", ""),
                "SYNEDARA_PUBLIC_TRUSTED_PROXIES": values.get("proxy_address") or "private_ranges"}
    return {"SYNEDARA_PUBLIC_BIND": "127.0.0.1", "SYNEDARA_PUBLIC_TRUSTED_PROXIES": "private_ranges"}


def proxy_problem(values):
    """(field, message) when a proxy on another host could not reach the bind address, else None; a value that is
    not an IP address at all is left to settings.validate."""
    if values.get("proxy_where") != "other":
        return None
    bind = values.get("public_bind", "")
    try:
        address = ipaddress.ip_address(bind)
    except ValueError:
        return None
    if address.is_loopback:
        return ("public_bind", f"SYNEDARA_PUBLIC_BIND={bind}: a proxy on another host cannot reach a loopback "
                               "address; give an address of this server on the proxy's network, or 0.0.0.0 for every one")
    if address.is_unspecified:
        return None
    try:
        with socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET) as probe:
            probe.bind((bind, 0))
    except OSError:
        return ("public_bind", f"SYNEDARA_PUBLIC_BIND={bind} is not an address of this server; give one of its own "
                               "addresses, or 0.0.0.0 for every one")
    return None


def server_name(settings):
    """How the LAN reaches this server: the host of SYNEDARA_LAN_URL, else its own host name."""
    return urlsplit(settings.get("SYNEDARA_LAN_URL") or "").hostname or socket.gethostname()


def outside_target(settings):
    """The public listener as the proxy or tunnel reaches it."""
    bind = settings.get("SYNEDARA_PUBLIC_BIND", "0.0.0.0")
    host = server_name(settings) if bind in ("0.0.0.0", "::", "") else bind
    return f"http://[{host}]:{settings['SYNEDARA_PUBLIC_PORT']}" if ":" in host else \
        f"http://{host}:{settings['SYNEDARA_PUBLIC_PORT']}"


def forward_line(settings):
    """What the proxy or tunnel must do, in one sentence."""
    return (f"Your proxy or tunnel must forward both {settings.get('SYNEDARA_MCP_URL', '')} and "
            f"{settings.get('SYNEDARA_AUTH_URL', '')} to {outside_target(settings)}, terminate HTTPS and keep the "
            "Host header.")


def proxy_fields(values, errors):
    e = errors.get
    return ("<fieldset><legend>Where your proxy or tunnel runs (online only)</legend>"
            + pages.select("proxy_where", "Your reverse proxy or tunnel endpoint runs", PROXY_CHOICES,
                           values.get("proxy_where", "this"), error=e("proxy_where"),
                           hint="On this server the public listener stays on 127.0.0.1. A proxy on another host "
                                "reaches it on an address of this server.")
            + pages.field("public_bind", "This server's address for the proxy (another host only)",
                          value=values.get("public_bind"), error=e("public_bind"),
                          hint="An IP address of this server the proxy can reach, or 0.0.0.0 for every one. The "
                               "listener answers only the two public host names; the Console is never on it.")
            + pages.field("proxy_address", "The proxy's IP address (optional, another host only)",
                          value=values.get("proxy_address"), error=e("proxy_address"),
                          hint="Only this address's X-Forwarded headers are trusted. Empty: any private-network "
                               "address.")
            + "</fieldset>")


def active(install):
    return install.exists() and bool(install.state().get("bare"))


def clear(install):
    """After the install succeeded: the wizard's values, secrets and inputs are no longer needed, and credential
    copies are not kept (the install holds its own)."""
    folder = install.runtime / "console"
    for name in ("wizard.json", "wizard-secrets.json", DRAFT, TEST_RECORD, APPLY_RECORD):
        (folder / name).unlink(missing_ok=True)
    shutil.rmtree(folder / "wizard-input", ignore_errors=True)


class Store:
    _lock = threading.Lock()  # one read-modify-write at a time (the Console serves requests in threads)

    def __init__(self, install):
        self.install = install
        self.folder = install.runtime / "console"

    def _read(self, name):
        try:
            return json.loads((self.folder / name).read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            raise SynedaraError(f"cannot read {self.folder / name}: {e}")

    def values(self):
        return self._read("wizard.json")

    def secrets(self):
        return self._read("wizard-secrets.json")

    def save(self, values=None, secrets=None):
        auth.folder(self.install)
        with self._lock:
            if values is not None:  # a None value removes that answer
                write_text_atomic(self.folder / "wizard.json", json.dumps(
                    {k: v for k, v in {**self.values(), **values}.items() if v is not None}) + "\n", 0o600)
            if secrets is not None:
                write_text_atomic(self.folder / "wizard-secrets.json", json.dumps(
                    {k: v for k, v in {**self.secrets(), **secrets}.items() if v is not None}) + "\n", 0o600)


# --- further LLM settings: lines of KEY=VALUE, credentials shown as <set> -----------------------

def parse_lines(text):
    values = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            raise SynedaraError(f"line {number}: not a KEY=VALUE line")
        values[key.strip()] = value.strip()
    return values


def masked(values):
    return "\n".join(f"{k}={SET if core_settings.SECRET_NAME.search(k) else v}" for k, v in values.items())


# --- steps -------------------------------------------------------------------------------------

def check_address(form, store):
    url = form.get("lan_url", "").strip()
    try:
        if not url:
            raise SynedaraError("Enter the address client machines use for this server, e.g. http://server.lan:8750")
        core_settings._check_url("SYNEDARA_LAN_URL", url)
    except SynedaraError as e:
        return {"lan_url": url}, {}, {"lan_url": str(e)}
    return {"lan_url": url}, {}, {}


def provider_list(store):
    """The engine's providers (engine_facts: an `llm providers` job, never inside a page request), or None; the
    terminal setup brings its own, read from the engine image directly."""
    if getattr(store, "provider_rows", None) is not None:
        return store.provider_rows
    return engine_facts.provider_list(store.install)


def load_providers(store, user):
    return engine_facts.load_providers(store.install, user)


DRAFT = "wizard-draft.json"
TEST_RECORD = "wizard-test.json"


def llm_state(values, secrets):
    """(LLM settings, Codex logins {key: auth.json}) the AI step saved. Answers saved before the AI step kept
    every LLM as an entry (api_key, codex_auth, extra) are read the same way."""
    if "llm_env" in secrets:
        return dict(secrets["llm_env"]), dict(secrets.get("codex") or {})
    env = parse_lines(secrets.get("extra", ""))
    if values.get("model"):
        env["HINDSIGHT_API_LLM_MODEL"] = values["model"]
    if secrets.get("api_key"):
        env["HINDSIGHT_API_LLM_API_KEY"] = secrets["api_key"]
    codex = secrets.get("codex_auth") if values.get("provider") == "openai-codex" else None  # as written before
    return llm_entries.with_strategy(env), ({"": codex} if codex else {})


def context(store, form=None):
    env, codex = llm_state(store.values(), store.secrets())
    new = [i for i in (form or {}).get("new", "").split(",") if i]
    draft = getattr(store, "draft", None) or llm_entries.Draft(store.install, DRAFT)  # the terminal's: in memory
    return llm_entries.Context(provider_list(store), env, store.values().get("provider", ""), codex, draft, new)


def ai_form(values, secrets):
    """The AI step's form as saved: every LLM as an entry (no credentials), the other settings as lines."""
    env, _ = llm_state(values, secrets)
    form, _ = llm_entries.form_from_env(env, values.get("provider", ""))
    form = {k: ("" if k.endswith("api_key") else v) for k, v in form.items()}  # credentials never in the form
    return {**form, "ai": values.get("ai", "off"), "provider": values.get("provider", ""),
            "extra": masked({k: v for k, v in env.items() if not llm_entries.owned(k)})}


def check_ai(form, store):
    """The AI step: the same checks as the AI page (llm_entries.check), every credential kept as a secret."""
    values = {"ai": form.get("ai", "off"), "provider": form.get("provider", "").strip().lower(),
              "model": form.get("model", "").strip()}
    secrets, errors = {}, {}
    if values["ai"] not in ("off", "on"):
        errors["ai"] = "SYNEDARA_AI must be off or on"
    if values["ai"] != "on":
        return values, secrets, errors
    try:
        ctx = context(store, form)
        llm_entries.form_ids(form)
    except SynedaraError as e:
        return values, secrets, {"provider": str(e)}
    values["form_typed"] = {k: v for k, v in form.items() if not k.endswith(("api_key", "codex_auth", "csrf"))}
    try:
        extra = parse_lines(form.get("extra", ""))
        unknown = [k for k, v in extra.items() if v == SET and k not in ctx.stored]
        if unknown:
            raise SynedaraError(f"{', '.join(unknown)}: {SET} keeps a stored value, but none is stored; enter it")
        extra = {k: (ctx.stored[k] if v == SET else v) for k, v in extra.items()}
        if any(llm_entries.owned(k) for k in extra):
            raise SynedaraError("each LLM's provider, model, credential, base URL and Codex login are set on "
                                "their own, not as further settings")
        core_settings.validate_pass_through(extra, core_settings.LLM_PREFIXES, "further LLM settings")
    except SynedaraError as e:
        errors["extra"] = str(e)
        extra = {}
    env, codex, entry_errors = llm_entries.check(form, ctx)
    errors.update(entry_errors)
    if errors:
        llm_entries.keep_typed(form, ctx)  # never shown again, kept for the corrected form
        return values, secrets, errors
    env = llm_entries.with_strategy({**extra, **env})
    _, stored_codex = llm_state(store.values(), store.secrets())
    kept = {}
    for entry_id in llm_entries.form_ids(form):
        key = llm_entries.codex_key(entry_id)
        if key is not None and llm_entries.values_of(form, entry_id)["provider"] == "openai-codex":
            if key in codex:
                kept[key] = codex[key]
            elif key in stored_codex and entry_id not in ctx.new:
                kept[key] = stored_codex[key]
    secrets.update({"llm_env": env, "codex": kept, "api_key": None, "codex_auth": None, "extra": None})
    ctx.draft.clear()
    return values, secrets, errors


def parse_banks(text):
    """Lines `id: mission | purpose` (mission and purpose optional)."""
    banks = []
    for line in (l.strip() for l in text.splitlines()):
        if not line:
            continue
        bank_id, _, rest = line.partition(":")
        mission, _, purpose = rest.partition("|")
        entry = {"id": bank_id.strip()}
        if mission.strip():
            entry["mission"] = mission.strip()
        if purpose.strip():
            entry["purpose"] = purpose.strip()
        banks.append(entry)
    return banks


def chosen_banks(values):
    """The full banks file when one is given (as on the Banks page), else the `id: mission | purpose` lines."""
    if values.get("banks_json", "").strip():
        return json.loads(values["banks_json"])
    return parse_banks(values.get("banks", ""))


def check_banks(form, store):
    values = {"banks": form.get("banks", ""), "banks_json": form.get("banks_json", "")}
    if values["banks_json"].strip():
        try:
            banks = json.loads(values["banks_json"])
            if not isinstance(banks, list) or not all(isinstance(b, dict) for b in banks):
                raise SynedaraError("expected a JSON list of bank entries")
            core_settings.validate_banks(banks)
        except (ValueError, SynedaraError) as e:
            return values, {}, {"banks_json": f"banks file: {e}"}
        return values, {}, {}
    try:
        core_settings.validate_banks(parse_banks(values["banks"]))
    except SynedaraError as e:
        return values, {}, {"banks": str(e)}
    return values, {}, {}


def check_rules(form, store):
    text = form.get("rules", "")
    try:
        instructions.check_text(text.encode(), "agent rules")
    except SynedaraError as e:
        return {"rules": text}, {}, {"rules": str(e)}
    return {"rules": text.strip()}, {}, {}


def candidate_settings(values):
    chosen = {"SYNEDARA_LAN_URL": values.get("lan_url", ""), "SYNEDARA_AI": values.get("ai", "off"),
              "SYNEDARA_ACCESS": values.get("access", "local")}
    if chosen["SYNEDARA_AI"] == "on":
        chosen["SYNEDARA_LLM_PROVIDER"] = values.get("provider", "")
    if chosen["SYNEDARA_ACCESS"] == "online":
        chosen.update({key: values.get(field, "") for field, key, _ in ONLINE_FIELDS})
        chosen.update(proxy_settings(values))
    for key, field in (("SYNEDARA_SCHEDULE_GUARD", "guard"), ("SYNEDARA_SCHEDULE_CHECK", "check")):
        if values.get(field):
            chosen[key] = values[field]
    return {k: v for k, v in chosen.items() if v != ""}


# Logins a person types (owner instruction 2026-11-21, SYN-48): field -> (secret, minimum length, spaces allowed,
# typed twice). The two client keys are optional: those of an install being moved, so enrolled machines keep working.
LOGINS = {"admin_ui_key": ("SYNEDARA_ADMIN_UI_KEY", 12, False, True),
          "oauth_password": ("SYNEDARA_MCP_OAUTH_USER_PASSWORD", 12, True, True),
          "import_tenant_key": ("SYNEDARA_TENANT_API_KEY", 1, False, False),
          "import_mcp_token": ("SYNEDARA_MCP_TOKEN", 1, False, False)}


def check_logins(form, store, access):
    """({"logins": {secret: value}}, errors): typed values checked with the core's rule; an empty field keeps the
    value given before. The admin UI key is required, and the OAuth user's password at online."""
    logins, errors = dict(store.secrets().get("logins") or {}), {}
    for field, (key, minimum, spaces, twice) in LOGINS.items():
        if field == "oauth_password" and access != "online":
            continue
        value = form.get(field, "")
        if not value:
            if twice and form.get(field + "2"):
                errors[field] = "Type it in both fields."
            continue
        problem = core_settings.typed_secret_problem(value, minimum=minimum, spaces=spaces)
        if problem:
            errors[field] = problem
        elif twice and value != form.get(field + "2", ""):
            errors[field + "2"] = "The two entries differ."
        else:
            logins[key] = value
    if not logins.get("SYNEDARA_ADMIN_UI_KEY") and "admin_ui_key" not in errors:
        errors["admin_ui_key"] = "The admin UI key is empty: choose the key you will sign in to the admin UI with."
    if access == "online" and not logins.get("SYNEDARA_MCP_OAUTH_USER_PASSWORD") and "oauth_password" not in errors:
        errors["oauth_password"] = (f"The sign-in password is empty: choose the password web assistants sign in with "
                                    f"(user {MCP_USER}).")
    return {"logins": logins}, errors


def check_access(form, store):
    values = {"access": form.get("access", "local")}
    values.update({field: form.get(field, "").strip() for field, _, _ in ONLINE_FIELDS})
    values.update(proxy_form(form))
    merged = {**store.values(), **values}
    try:
        core_settings.validate({**store.install.settings(), **candidate_settings(merged)}, chosen_banks(merged))
    except SynedaraError as e:
        text = str(e)
        return values, {}, {field_of(text): text}
    problem = proxy_problem(values) if values["access"] == "online" else None
    if problem:
        return values, {}, {problem[0]: problem[1]}
    secrets, errors = check_logins(form, store, values["access"])
    return values, ({} if errors else secrets), errors


def check_schedules(form, store):
    values = {"schedule": form.get("schedule", "off"), "guard": form.get("guard", "").strip(),
              "check": form.get("check", "").strip()}
    errors = {}
    for field, key in (("guard", "SYNEDARA_SCHEDULE_GUARD"), ("check", "SYNEDARA_SCHEDULE_CHECK")):
        try:
            schedule.lines(store.install, {**store.install.settings(), "SYNEDARA_SCHEDULE_GUARD": "0 0 * * *",
                                           "SYNEDARA_SCHEDULE_CHECK": "0 0 * * *", key: values[field]})
        except SynedaraError as e:
            errors[field] = str(e)
    return values, {}, errors


CHECKS = {"address": check_address, "ai": check_ai, "banks": check_banks, "rules": check_rules,
          "access": check_access, "schedules": check_schedules}


# --- pages ---------------------------------------------------------------------------------------

def steps_nav(current):
    mark = ' aria-current="step"'
    items = "".join(f'<li><a href="/wizard/{name}"{mark if name == current else ""}>{escape(label)}</a></li>'
                    for name, label in STEPS)
    return f'<nav aria-label="Setup steps"><ol class="steps">{items}</ol></nav>'


def step_body(name, values, secrets, errors, store):
    e = errors.get
    if name == "address":
        return pages.field("lan_url", "Address client machines use for this server", value=values.get("lan_url"),
                           error=e("lan_url"), hint="e.g. http://server.lan:8750 (the LAN listener)")
    if name == "ai":
        shown = values.get("form_typed") or ai_form(values, secrets)
        shown = {**shown, "ai": values.get("ai", shown.get("ai", "off"))}
        try:
            entries = llm_entries.entries_of_form(shown)
        except SynedaraError as error:  # a changed hidden list: the saved step again, with the reason
            errors = {**errors, "ai": str(error)}
            shown = {**ai_form(values, secrets), "ai": shown["ai"]}
            entries = llm_entries.entries_of_form(shown)
        ctx = context(store, shown)
        return (pages.select("ai", "AI", [("off", "off: store and recall"),
                                          ("on", "on: facts, consolidation, reflect, knowledge pages")],
                             shown.get("ai", "off"), error=errors.get("ai"))
                + llm_entries.entries_form(shown, entries, errors, ctx.rows, ctx)
                + pages.textarea("extra", "Further LLM settings (failover strategy, timeouts and the like)",
                                 shown.get("extra", ""), error=e("extra"),
                                 hint="One KEY=VALUE per line; credentials show as <set>. Each LLM's provider, "
                                      "model, credential, base URL and Codex login are set in its own fields above."))
    if name == "banks":
        return (banks_page.key_help(simple_lines=True)
                + pages.textarea("banks", "Banks", values.get("banks", ""), error=e("banks"),
                                 hint="One bank per line: id: mission | purpose (mission and purpose optional).")
                + pages.textarea("banks_json", "Or a full banks file (JSON)", values.get("banks_json", ""),
                                 error=e("banks_json"),
                                 hint="A JSON list of bank entries, as in the example file, each bank with its full "
                                      "configuration; when given, it replaces the lines above. The engine checks it "
                                      "during the install."))
    if name == "rules":
        return pages.textarea("rules", "Agent rules", values.get("rules", ""), error=e("rules"),
                              hint="What every connected agent should store and recall; may stay empty.")
    if name == "access":
        fields = "".join(pages.field(field, label, value=values.get(field), error=e(field))
                         for field, _, label in ONLINE_FIELDS)
        return (pages.select("access", "Access", [("local", "local: LAN only"),
                                                  ("online", "online: also web assistants over the internet")],
                             values.get("access", "local"), error=e("access"))
                + "<fieldset><legend>Online access only</legend>" + fields + "</fieldset>"
                + proxy_fields(values, errors) + login_fields(secrets, errors))
    if name == "schedules":
        return (pages.select("schedule", "Daily guard and check, and the LLM watch every 5 minutes",
                             [("on", "on"), ("off", "off")],
                             values.get("schedule", "on"), error=e("schedule"))
                + pages.field("guard", "Guard time (cron)", value=values.get("guard", "30 3 * * *"), error=e("guard"))
                + pages.field("check", "Check time (cron)", value=values.get("check", "0 4 * * *"), error=e("check")))
    return ""


def ai_lines(values, secrets):
    """Each LLM the AI step holds, in plain words (credentials only as set), then the further settings."""
    env, codex = llm_state(values, secrets)
    lines = []
    for row in llm_entries.from_env(env, values.get("provider", "")):
        key = llm_entries.codex_key(row["id"])
        lines.append(f"{llm_entries.label(row['id'])}: {row['provider'] or 'as the default'}, model "
                     f"{row['model']}" + (f", base URL {row['base_url']}" if row["base_url"] else "")
                     + (", credential set" if env.get(llm_entries.prefix(row["id"]) + "API_KEY") else "")
                     + (", Codex login set" if key is not None and key in codex else ""))
    return lines + [f"LLM setting: {line}" for line in
                    masked({k: v for k, v in env.items() if not llm_entries.owned(k)}).splitlines()]


def login_fields(secrets, errors):
    """The logins a person types: write-only fields, "set" once given."""
    stored = secrets.get("logins") or {}

    def hint(key, text):
        return "set: leave empty to keep it" if stored.get(key) else text

    def twice(field, label, key, text):
        return (pages.field(field, label, kind="password", error=errors.get(field), autocomplete="new-password",
                            hint=hint(key, text))
                + pages.field(field + "2", label + " again", kind="password", error=errors.get(field + "2"),
                              autocomplete="new-password"))
    return ("<fieldset><legend>Logins you type yourself</legend>"
            + twice("admin_ui_key", "Admin UI key", "SYNEDARA_ADMIN_UI_KEY",
                    "You type it to sign in to Hindsight's admin UI (memories, documents, pages). At least 12 "
                    "characters, no spaces. It is never shown again; change it on the Access page.")
            + twice("oauth_password", "Sign-in password for web assistants (online access only)",
                    "SYNEDARA_MCP_OAUTH_USER_PASSWORD",
                    f"Web assistants such as claude.ai sign in as user {MCP_USER} with it. At least 12 characters.")
            + "</fieldset><fieldset><legend>Moving an existing install (optional)</legend>"
            "<p>Give the keys of the install this one replaces, so its connected machines keep working without "
            "connecting again. Leave both empty for new keys.</p>"
            + pages.field("import_tenant_key", "Existing tenant API key", kind="password",
                          error=errors.get("import_tenant_key"),
                          hint=hint("SYNEDARA_TENANT_API_KEY", "SYNEDARA_TENANT_API_KEY of the old install."))
            + pages.field("import_mcp_token", "Existing MCP token", kind="password",
                          error=errors.get("import_mcp_token"),
                          hint=hint("SYNEDARA_MCP_TOKEN", "SYNEDARA_MCP_TOKEN of the old install."))
            + "</fieldset>")


def summary_lines(values, secrets, install):
    lines = [f"Address for clients: {values.get('lan_url', '')}", f"AI: {values.get('ai', 'off')}"]
    if values.get("ai") == "on":
        lines += ai_lines(values, secrets)
    lines += [f"Bank: {b['id']}" + (f" — {b.get('purpose') or b.get('mission')}" if b.get("purpose") or
                                    b.get("mission") else "") + (" (full configuration)" if b.get("template") else "")
              for b in chosen_banks(values)]
    lines.append("Agent rules: " + ("set" if values.get("rules") else "none"))
    lines.append(f"Access: {values.get('access', 'local')}")
    logins = secrets.get("logins") or {}
    lines.append("Admin UI key: " + ("set" if logins.get("SYNEDARA_ADMIN_UI_KEY") else "not set"))
    if values.get("access") == "online":
        lines.append(f"Sign-in password of {MCP_USER}: " + ("set" if logins.get("SYNEDARA_MCP_OAUTH_USER_PASSWORD")
                                                             else "not set"))
    if logins.get("SYNEDARA_TENANT_API_KEY") or logins.get("SYNEDARA_MCP_TOKEN"):
        lines.append("Client keys: imported from the install being moved")
    if values.get("access") == "online":
        lines.append(forward_line({**candidate_settings(values),
                                   "SYNEDARA_PUBLIC_PORT": install.settings()["SYNEDARA_PUBLIC_PORT"]}))
    lines.append("Daily guard and check, and the LLM watch: " + (
        f"on ({values.get('guard')}, {values.get('check')}; the watch every 5 minutes)"
        if values.get("schedule") == "on" else "off"))
    return lines


def page(name, user, csrf, store, errors=None, values=None):
    errors = errors or {}
    stored = store.values()
    values = {**stored, **(values or {})}
    secrets = store.secrets()
    title = dict(STEPS)[name]
    if name == "summary":
        missing = [label for step, label in STEPS[:-1] if step not in stored.get("done", [])]
        items = "".join(f"<li>{escape(line)}</li>" for line in summary_lines(values, secrets, store.install))
        problems = [] if missing else summary_problems(store)
        refused = "".join(f'<li><a href="/wizard/{escape(step)}#{escape(field)}">{escape(dict(STEPS)[step])}</a>: '
                          f"{escape(message)}</li>" for step, field, message in problems)
        body = (f"{steps_nav(name)}<section><ul>{items}</ul>"
                + (f'<p class="error">Still to do: {escape(", ".join(missing))}.</p>' if missing else
                   f'<div class="error" role="alert"><p>Correct these steps before installing:</p><ul>{refused}</ul>'
                   "</div>" if problems else
                   f'<form method="post" action="/wizard/summary">{pages.hidden(csrf)}'
                   '<button type="submit">Install</button></form>') + "</section>")
        return pages.layout(f"Setup: {title}", body, user=user, csrf=csrf, errors=errors)
    test = ai_step_extras(store, csrf) if name == "ai" else ""
    head = current_ai(stored, secrets, store) if name == "ai" else ""
    default = ('<button type="submit" name="action" value="save" class="default-action" tabindex="-1" '
               'aria-hidden="true">Save and continue</button>') if name == "ai" else ""
    body = (f'{steps_nav(name)}{head}<form method="post" action="/wizard/{name}" novalidate>{pages.hidden(csrf)}'
            f'{default}{step_body(name, values, secrets, errors, store)}<button type="submit" name="action" '
            f'value="save">Save and continue</button></form>{test}')
    return pages.layout(f"Setup: {title}", body, user=user, csrf=csrf, errors=errors)


def last_test(install):
    try:
        job_id = json.loads((install.runtime / "console" / TEST_RECORD).read_text()).get("job")
    except (FileNotFoundError, ValueError):
        return None
    return jobs.status(install, job_id) if job_id else None


def current_ai(values, secrets, store):
    """What the AI step holds now, in plain words, with the last connection test and its time."""
    if "ai" not in values.get("done", []):
        return ('<section aria-labelledby="current"><h2 id="current">Current setup</h2><p>Not saved yet: AI is off '
                "until this step is saved with AI on.</p></section>")
    items = "".join(f"<li>{escape(line)}</li>" for line in
                    (ai_lines(values, secrets) if values.get("ai") == "on" else []))
    job = last_test(store.install)
    tested = (f"Last connection test: {job['status']} (started {job.get('started') or ''})." if job else
              "Not tested yet.")
    return ('<section aria-labelledby="current"><h2 id="current">Current setup</h2>'
            f'<p>AI is <strong>{escape(values.get("ai", "off"))}</strong>. {escape(tested)}</p>'
            f"<ul>{items}</ul></section>")


def ai_step_extras(store, csrf):
    """Load the provider list and Test, each a job whose progress and outcome show on this step."""
    stored = store.values()
    html = ""
    job_id, job = engine_facts.last_job(store.install)
    if provider_list(store) is None:
        html += (f'<form method="post" action="/wizard/ai/providers">{pages.hidden(csrf)}<p>The provider list comes '
                 "from the engine image, which may first be downloaded.</p><button type=\"submit\" class=\"secondary\">Load the engine's "
                 "provider list</button></form>")
    html += pages.job_progress(job, "Loading the engine's provider list",
                               "The list is loaded." if provider_list(store) is not None else "")
    env, codex = llm_state(stored, store.secrets())
    if stored.get("ai") == "on" and "ai" in stored.get("done", []):
        if codex or stored.get("provider") == "openai-codex":
            html += ("<p>A Codex login is verified during the install, inside the engine: a test before would "
                     "rotate its token in a copy and leave the stored login stale.</p>")
        else:
            html += (f'<form method="post" action="/wizard/ai/test">{pages.hidden(csrf)}'
                     '<button type="submit" class="secondary">Test the connection</button></form>')
    html += pages.job_progress(last_test(store.install), "Connection test")
    return f"<section>{html}</section>" if html else ""


APPLY_RECORD = "wizard-apply.json"


def running_apply(install):
    """The id of the wizard's install job while it runs, else None."""
    try:
        job_id = json.loads((install.runtime / "console" / APPLY_RECORD).read_text()).get("job")
    except (FileNotFoundError, ValueError):
        return None
    job = jobs.status(install, job_id) if job_id else None
    return job_id if job and job["status"] == "running" else None


def summary_problems(store):
    """[(step, field, message)]: every saved step checked again with its own check, so a later step cannot
    leave an earlier one wrong (a default bank removed in the banks step after the access step named it). The
    engine dry-run of the Banks page needs a running engine, which a bare install does not have."""
    values, secrets = store.values(), store.secrets()
    problems = []
    for step in NAMES[:-1]:
        form = {**ai_form(values, secrets), "ai": values.get("ai", "off")} if step == "ai" else dict(values)
        _, _, errors = CHECKS[step](form, store)
        problems += [(step, field, message) for field, message in errors.items()]
    return problems


def save_step(name, form, store):
    """(next location, None) after a valid step, or (None, (values, errors)) to show again."""
    values, secrets, errors = CHECKS[name](form, store)
    if errors:
        return None, (values, errors)
    done = sorted(set(store.values().get("done", [])) | {name})
    values.pop("form_typed", None)
    store.save(values={**values, "done": done}, secrets=secrets)
    return f"/wizard/{NAMES[NAMES.index(name) + 1]}", None


# --- apply ---------------------------------------------------------------------------------------

def llm_values(values, secrets):
    return llm_state(values, secrets)[0]


def write_inputs(store, folder=None):
    """The install's inputs, from the wizard: settings, banks, rules, LLM settings and a Codex login (0600);
    into `folder` (the terminal setup's own), else the Console's wizard-input."""
    values, secrets = store.values(), store.secrets()
    if folder is None:
        folder = auth.folder(store.install) / "wizard-input"
        folder.mkdir(exist_ok=True)
    os.chmod(folder, 0o700)
    options = {}
    current = store.install.settings()  # an answer equal to it changes nothing and is not recorded as set
    write_env(folder / "settings.env", {k: v for k, v in candidate_settings(values).items() if current.get(k) != v},
              header="From the setup wizard.")
    options["settings"] = str(folder / "settings.env")
    write_text_atomic(folder / "banks.json", json.dumps(chosen_banks(values)) + "\n", 0o600)
    options["banks_file"] = str(folder / "banks.json")
    write_text_atomic(folder / "instructions.md", values.get("rules", ""), 0o600)
    options["instructions"] = str(folder / "instructions.md")
    if values.get("ai") == "on":
        write_env(folder / "llm.env", llm_values(values, secrets), header="From the setup wizard. Never print it.")
        options["llm_env"] = str(folder / "llm.env")
        specs = []
        for key, text in sorted(llm_state(values, secrets)[1].items()):
            login = folder / llm.login_name(key)
            login.mkdir(exist_ok=True)
            os.chmod(login, 0o700)
            write_text_atomic(login / "auth.json", text, 0o600)
            specs.append(f"{key}={login}" if key else str(login))
        if specs:
            options["codex_login"] = specs
    logins = dict(secrets.get("logins") or {})
    if values.get("access") != "online":
        logins.pop("SYNEDARA_MCP_OAUTH_USER_PASSWORD", None)
    if logins:
        write_env(folder / "secrets.env", logins, header="From the setup wizard. Never print it.")
        options["secrets_file"] = str(folder / "secrets.env")
    options["schedule"] = values.get("schedule") == "on"
    return options


def apply(store, user):
    job_id = jobs.start(store.install, {"command": ["install"], "options": write_inputs(store)}, user=user)
    write_text_atomic(store.install.runtime / "console" / APPLY_RECORD, json.dumps({"job": job_id}) + "\n", 0o600)
    return job_id


def test_connection(store, user):
    values, secrets = store.values(), store.secrets()
    if values.get("ai") != "on" or not values.get("provider"):
        raise SynedaraError("Save the AI step with AI on and a provider first.")
    if values["provider"] == "openai-codex" or llm_state(values, secrets)[1]:
        raise SynedaraError("A Codex login is verified during the install, inside the engine.")
    folder = auth.folder(store.install) / "wizard-input"
    folder.mkdir(exist_ok=True)
    os.chmod(folder, 0o700)
    write_env(folder / "test-llm.env", llm_values(values, secrets), header="Connection test. Never print it.")
    job_id = jobs.start(store.install, {"command": ["llm", "test"],
                                        "options": {"provider": values.get("provider", ""),
                                                    "llm_env": str(folder / "test-llm.env")}}, user=user,
                        cleanup=[folder / "test-llm.env"])
    write_text_atomic(store.install.runtime / "console" / TEST_RECORD, json.dumps({"job": job_id}) + "\n", 0o600)
    return job_id
