"""The Advanced settings page (guide Phase 7.12): every operator setting no other page covers, with its default,
current value and explanation (from docs/settings.md, the one place they are written), and the engine pass-through
settings (set, changed, removed; credentials write-only). A change is checked as configure checks it, shown with
the services that restart, and applied by configure after a confirmation. A credential typed here is kept on the
server in a 0600 file until it is applied, never sent back to the browser.
"""
import json
import os
import re
import secrets
import shutil
import time
from html import escape

from synedara_cli import settings as core_settings
from synedara_cli.settings import LLM_PREFIXES, PASS_THROUGH_PREFIX, REPO, SECRET_NAME, STACK
from synedara_cli.util import SynedaraError, read_env, write_env, write_text_atomic
from . import auth, jobs, pages

HEALTH = [f"SYNEDARA_{s}_HEALTH_{p}" for s in ("ENGINE", "GATEWAY", "EMBEDDINGS", "AUTH")
          for p in ("INTERVAL", "RETRIES", "START_PERIOD")]
GROUPS = (("Addresses", ["SYNEDARA_LAN_URL", "SYNEDARA_REALM"]),
          ("Listeners", ["SYNEDARA_LAN_BIND", "SYNEDARA_LAN_PORT", "SYNEDARA_EXTRA_LAN_PORTS", "SYNEDARA_PUBLIC_BIND",
                         "SYNEDARA_PUBLIC_PORT", "SYNEDARA_PUBLIC_TRUSTED_PROXIES", "SYNEDARA_AUTH_ADMIN_BIND",
                         "SYNEDARA_AUTH_ADMIN_PORT", "SYNEDARA_ENROLL_BIND", "SYNEDARA_ENROLL_PORT"]),
          ("The Synedara Console", ["SYNEDARA_CONSOLE_BIND", "SYNEDARA_CONSOLE_PORT", "SYNEDARA_CONSOLE_TLS",
                                    "SYNEDARA_CONSOLE_TLS_CERT", "SYNEDARA_CONSOLE_TLS_KEY"]),
          ("Resources", [f"SYNEDARA_{s}_{r}" for s in ("ENGINE", "EMBEDDINGS", "GATEWAY", "AUTH", "MCP")
                         for r in ("CPUS", "MEMORY")]),
          ("Health checks", HEALTH),
          ("Engine", ["SYNEDARA_ENGINE_WORKER_ID", "SYNEDARA_ENGINE_IMAGE_OVERRIDE", "SYNEDARA_RERANKER_PROVIDER",
                      "SYNEDARA_ENGINE_THREADS", "SYNEDARA_RERANKER_CANDIDATES_LOW", "SYNEDARA_RERANKER_BUCKET_BATCHING",
                      "SYNEDARA_REFLECT_MAX_ITERATIONS", "SYNEDARA_REFLECT_WALL_TIMEOUT"]),
          ("Clients", ["SYNEDARA_CLIENT_DEFAULT_BANK", "SYNEDARA_CLIENT_SURVEY_REFRESH_COMMITS",
                       "SYNEDARA_CLIENT_AUTO_INJECT"]),
          ("Preflight minimums", list(core_settings.MINIMUMS)),
          ("Alerts", [key for key, _, _ in core_settings.ALERT_NUMBERS]))
KEYS = [key for _, keys in GROUPS for key in keys]
CHOICES = {"SYNEDARA_CONSOLE_TLS": ("off", "on"), "SYNEDARA_RERANKER_PROVIDER": core_settings.RERANKERS,
           "SYNEDARA_RERANKER_BUCKET_BATCHING": ("true", "false"), "SYNEDARA_CLIENT_AUTO_INJECT": core_settings.AUTO_INJECT}
PENDING_SECONDS = 3600
ENGINE_KEY = re.compile(r"^[A-Z0-9_]+$")
ONLINE_ONLY = ("SYNEDARA_PUBLIC_BIND", "SYNEDARA_PUBLIC_PORT", "SYNEDARA_AUTH_ADMIN_BIND", "SYNEDARA_AUTH_ADMIN_PORT",
               "SYNEDARA_PUBLIC_TRUSTED_PROXIES")  # their services run only at access=online


def explanations():
    """{key: meaning} from docs/settings.md's tables: `A`, `B` rows, `X_CPUS` / `_MEMORY` shorthands, and
    `X_HEALTH_*` wildcards with their (`_SUFFIX`, ...) list."""
    found = {}
    for line in (REPO / "docs" / "settings.md").read_text().splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not line.startswith("| `SYNEDARA_") or len(cells) < 2:  # setting | [default |] meaning
            continue
        tokens = re.findall(r"`([^`]+)`", cells[0])
        wildcards = [t[:-1] for t in tokens if t.startswith("SYNEDARA_") and t.endswith("_*")]
        suffixes = [t for t in tokens if t.startswith("_")]
        keys, last = [], None
        for token in tokens:
            if token.startswith("SYNEDARA_") and not token.endswith("*"):
                keys.append(token)
                last = token
            elif token.startswith("_") and last and not wildcards:
                keys.append(last.rsplit("_", 1)[0] + token)
        keys += [w + s[1:] for w in wildcards for s in suffixes]
        for key in keys:
            found[key] = cells[-1]
    return found


def credential(key):
    return bool(SECRET_NAME.search(key))


def restarts(keys, engine_changed, access="local"):
    """Which services a change of these settings restarts (compose recreates what its configuration changed);
    the online services only run at access=online."""
    services = []
    if access != "online":
        keys = [k for k in keys if k not in ONLINE_ONLY and not k.startswith(("SYNEDARA_AUTH_", "SYNEDARA_MCP_"))]

    def add(name):
        if name not in services:
            services.append(name)
    if engine_changed:
        add("engine")
    for key in keys:
        if key in ("SYNEDARA_ENGINE_WORKER_ID", "SYNEDARA_RERANKER_PROVIDER") or key.startswith("SYNEDARA_ENGINE_") \
                and key != "SYNEDARA_ENGINE_IMAGE_OVERRIDE":
            add("engine")
        elif key.startswith("SYNEDARA_EMBEDDINGS_"):
            add("embeddings")
        elif key.startswith("SYNEDARA_GATEWAY_") or key in (
                "SYNEDARA_LAN_BIND", "SYNEDARA_LAN_PORT", "SYNEDARA_EXTRA_LAN_PORTS", "SYNEDARA_PUBLIC_BIND",
                "SYNEDARA_PUBLIC_PORT", "SYNEDARA_PUBLIC_TRUSTED_PROXIES", "SYNEDARA_AUTH_ADMIN_BIND",
                "SYNEDARA_AUTH_ADMIN_PORT"):
            add("gateway")  # every published port is the gateway's
        elif key.startswith("SYNEDARA_AUTH_"):
            add("auth")
        elif key.startswith("SYNEDARA_MCP_"):
            add("mcp")
        elif key.startswith("SYNEDARA_CONSOLE_"):
            add("the Synedara Console")
    later = "; the image override is used at the next upgrade" if "SYNEDARA_ENGINE_IMAGE_OVERRIDE" in keys else ""
    return (", ".join(services) or "nothing") + later


def page(user, csrf, install, values=None, errors=None):
    values, errors = values or {}, errors or {}
    settings, defaults, meaning = install.settings(), read_env(STACK / "defaults.env"), explanations()
    sections = ""
    for group, keys in GROUPS:
        fields = ""
        for key in keys:
            current = values.get(key, settings.get(key, ""))
            default = "default: the first bank" if key == "SYNEDARA_CLIENT_DEFAULT_BANK" else \
                f"default {defaults.get(key) or 'empty'}"
            hint = f"{meaning.get(key, '')} ({default})"
            if key in CHOICES:
                fields += pages.select(key, key, [(c, c) for c in CHOICES[key]], current, error=errors.get(key),
                                       hint=hint)
            else:
                fields += pages.field(key, key, value=current, error=errors.get(key), hint=hint)
        sections += f"<fieldset><legend>{escape(group)}</legend>{fields}</fieldset>"
    engine = read_env(install.engine_env_file) if install.engine_env_file.exists() else {}
    rows = "".join(
        pages.checkbox(f"unset-{key}", f"{key} = {'set' if credential(key) else value} (tick to remove it)",
                       checked=values.get(f"unset-{key}") == "yes")
        for key, value in sorted(engine.items()))
    pass_through = ("<fieldset><legend>Engine settings</legend><p>Further engine settings (<code>HINDSIGHT_API_*</code>), "
                    "passed through unchanged; LLM settings are on the AI and models page.</p>"
                    + (rows or "<p>None set.</p>")
                    + pages.textarea("engine_add", "Add or change (one KEY=VALUE per line)", values.get("engine_add", ""),
                                     error=errors.get("engine_add"), rows=3,
                                     hint="Not for credentials: they go in the fields below, never shown again.")
                    + pages.field("credential_name", "Credential: its name", value=values.get("credential_name"),
                                  error=errors.get("credential_name"), hint="such as HINDSIGHT_API_RERANKER_TEI_API_KEY")
                    + pages.field("credential_value", "Credential: its value", kind="password",
                                  error=errors.get("credential_value"))
                    + "</fieldset>")
    general = (f'<p class="error" id="settings-form" tabindex="-1">{escape(errors["settings-form"])}</p>'
               if errors.get("settings-form") else "")
    body = (f'{general}<form method="post" action="/settings" novalidate>{pages.hidden(csrf)}{sections}{pass_through}'
            '<div class="actions sticky"><button type="submit">Review the change</button></div></form>')
    return pages.layout("Advanced settings", body, user=user, csrf=csrf, errors=errors, current="/settings")


def check(install, form):
    """(plan, values, errors): the changed settings checked as configure checks them, the engine lines checked."""
    values = {k: v for k, v in form.items() if k != "csrf"}
    settings = install.settings()
    changed = {k: form.get(k, "").strip() for k in KEYS if k in form and form.get(k, "").strip() != settings.get(k, "")}
    errors = {}
    try:
        core_settings.validate({**settings, **changed}, install.banks())
    except SynedaraError as e:  # at the changed field it names, else the first field it names, else the form
        named = [k for _, k in sorted((str(e).find(k), k) for k in KEYS if k in str(e))]
        changed_named = [k for k in named if k in changed]
        errors[(changed_named or named or ["settings-form"])[0]] = str(e)
    engine = read_env(install.engine_env_file) if install.engine_env_file.exists() else {}
    unset = sorted(k for k in engine if form.get(f"unset-{k}") == "yes")
    added = {}
    for line in form.get("engine_add", "").splitlines():
        if not line.strip():
            continue
        key, sep, value = line.strip().partition("=")
        key = key.strip()
        if not sep or not key:
            errors["engine_add"] = f"Each line is KEY=VALUE, got {line.strip()!r}"
        elif not ENGINE_KEY.match(key):
            errors["engine_add"] = f"{key!r}: a setting's name is upper-case letters, digits and _"
        elif key in unset:
            errors["engine_add"] = f"{key}: both removed and set; do one"
        elif not key.startswith(PASS_THROUGH_PREFIX):
            errors["engine_add"] = f"{key}: an engine setting starts with {PASS_THROUGH_PREFIX}"
        elif key.startswith(LLM_PREFIXES):
            errors["engine_add"] = f"{key}: an LLM setting; set it on the AI and models page"
        elif core_settings.stack_key_problem(key):
            errors["engine_add"] = core_settings.stack_key_problem(key)
        elif credential(key):
            errors["engine_add"] = f"{key}: a credential; give it in the credential fields (never shown again)"
        else:
            added[key] = value
    name, secret = form.get("credential_name", "").strip(), form.get("credential_value", "")
    if name or secret:
        if not name.startswith(PASS_THROUGH_PREFIX) or name.startswith(LLM_PREFIXES) or not ENGINE_KEY.match(name):
            errors["credential_name"] = f"an engine credential's name starts with {PASS_THROUGH_PREFIX} (not an LLM one)"
        elif not credential(name):
            errors["credential_name"] = (f"{name}: not a credential name (shown in clear everywhere); give it as a "
                                         "KEY=VALUE line")
        elif name in unset:
            errors["credential_name"] = f"{name}: both removed and set; do one"
        elif not secret or secret != secret.strip() or "\n" in secret:
            errors["credential_value"] = "the value: one line, no spaces at its edges"
        else:
            added[name] = secret
    if not errors and not (changed or unset or added):
        errors["settings-form"] = "Nothing changed."
    return {"set": changed, "unset": unset, "added": added}, values, errors


def save_pending(install, plan):
    """The plan in a new 0700 folder (credentials in a 0600 engine.env there); returns its id."""
    sweep(install)
    pending = secrets.token_hex(16)
    folder = auth.folder(install) / f"settings-input-{pending}"
    folder.mkdir(mode=0o700)
    if plan["added"]:
        write_env(folder / "engine.env", plan["added"], header="From the Advanced settings page. Never print it.")
    write_text_atomic(folder / "plan.json", json.dumps({"created": time.time(), "set": plan["set"],
                                                        "unset": plan["unset"],
                                                        "added": sorted(plan["added"])}) + "\n", 0o600)
    return pending


def confirm(user, csrf, install, plan, pending):
    current = install.settings()
    lines = [f"{k}: {current.get(k) or '(empty)'} -> {v or '(empty)'}" for k, v in plan["set"].items()]
    lines += [f"{k}: removed" for k in plan["unset"]]
    lines += [f"{k}: set (not shown)" if credential(k) else f"{k}: {v}" for k, v in plan["added"].items()]
    lines.append("Restarts: " + restarts(list(plan["set"]), bool(plan["unset"] or plan["added"]),
                                         {**current, **plan["set"]}.get("SYNEDARA_ACCESS", "local")))
    return pages.confirm_page(user, csrf, "Apply these settings?", lines, {}, [], action="/settings/apply",
                              fields={"pending": pending})


def apply(install, user, pending):
    if not re.match(r"^[0-9a-f]{32}$", pending or ""):
        raise SynedaraError("This change is no longer open: review it again.")
    folder = install.runtime / "console" / f"settings-input-{pending}"
    claimed = folder.with_name(f"settings-applying-{pending}")
    closed = SynedaraError("This change is no longer open (applied, or older than an hour): review it again.")
    try:
        os.rename(folder, claimed)  # one confirmation, one apply
    except OSError:
        raise closed
    try:
        plan = json.loads((claimed / "plan.json").read_text())
        if time.time() - plan["created"] > PENDING_SECONDS:
            raise ValueError("expired")
    except (OSError, ValueError, KeyError, TypeError):
        shutil.rmtree(claimed, ignore_errors=True)
        raise closed
    options = {"set": [f"{k}={v}" for k, v in plan["set"].items()], "leave_bank_diff": True}
    if plan["unset"]:
        options["unset_engine_setting"] = plan["unset"]
    if (claimed / "engine.env").exists():
        options["engine_env"] = str(claimed / "engine.env")
    return jobs.start(install, {"command": ["configure"], "options": options}, user=user, cleanup=[claimed])


def sweep(install):
    """Changes reviewed but never applied: their folders (credentials) deleted after an hour."""
    cutoff = time.time() - PENDING_SECONDS
    for folder in (install.runtime / "console").glob("settings-input-*"):
        try:
            if folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue
