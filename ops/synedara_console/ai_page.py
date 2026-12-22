"""The AI and models page (guide Phase 7.4): the configured LLMs with their last verification, an edit form
checked with the operations core's rules, a preview of every change, apply as a `configure` job, and a test.

A credential never leaves the server once saved: the page shows "set" or "not set". A previewed change, which
may hold a new credential, is kept in <runtime>/console/ai-pending.json (0600) under its own id, until it is
applied (with that id), cancelled, replaced by a newer preview, or expired. The job's input files are deleted
when the job has ended, whatever its outcome (jobs.start cleanup).
"""
import json
import os
import secrets
import time
from html import escape

from synedara_cli import llm, settings as core_settings
from synedara_cli.util import SynedaraError, read_env, write_env, write_text_atomic
from . import auth, engine_facts, jobs, llm_entries, pages
from .wizard import SET, parse_lines

OPERATIONS = (("retain", "HINDSIGHT_API_RETAIN_LLM_", "RETAIN"), ("reflect", "HINDSIGHT_API_REFLECT_LLM_", "REFLECT"),
              ("consolidation", "HINDSIGHT_API_CONSOLIDATION_LLM_", "CONSOLIDATION"),
              ("mental_model_refresh", "HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_", "MENTAL_MODEL_REFRESH"),
              ("vision", "HINDSIGHT_API_VLM_", None))
CHAINS = (("default", "HINDSIGHT_API_LLM_", ""),) + tuple((s, p, o) for s, p, o in OPERATIONS if o)
PENDING_SECONDS = 15 * 60


def managed(key):
    """Settings Synedara writes itself from a Codex login: never edited as further settings."""
    return key.endswith("CODEX_HOME")


def members(values, prefix):
    """The failover members 1..n of a chain, as upstream reads them: stopping at the first gap
    (config.py:3149-3203 at v1.3.0)."""
    n = 1
    while values.get(f"{prefix}{n}_PROVIDER"):
        yield n
        n += 1


def configured(install):
    """[{slot, role, provider, model, credential}] of every LLM the settings configure. A vision model set as a
    further engine setting (engine.env) is shown too, marked as such."""
    settings = install.settings()
    if settings.get("SYNEDARA_AI") != "on":
        return []
    engine = {k: v for k, v in read_env(install.engine_env_file).items() if k.startswith("HINDSIGHT_API_VLM_")}
    values = {**engine, **read_env(install.llm_env_file)}
    logins = set(install.state().get("codex_logins", []))

    def credential(prefix, login_key):
        if values.get(prefix + "API_KEY"):
            return "set"
        return "Codex login" if login_key is not None and login_key in logins else "not set"
    rows = [{"slot": "default", "role": "primary", "provider": settings.get("SYNEDARA_LLM_PROVIDER", ""),
             "model": values.get("HINDSIGHT_API_LLM_MODEL", "(default)"),
             "credential": credential("HINDSIGHT_API_LLM_", "")}]
    for slot, prefix, op in OPERATIONS:
        if values.get(prefix + "PROVIDER") or values.get(prefix + "MODEL"):
            where = " (further engine setting)" if prefix + "MODEL" in engine and slot == "vision" else ""
            rows.append({"slot": slot, "role": "primary", "provider": values.get(prefix + "PROVIDER", "(as default)"),
                         "model": values.get(prefix + "MODEL", "(default)") + where,
                         "credential": credential(prefix, None)})
    for slot, prefix, op in CHAINS:
        for n in members(values, prefix):
            rows.append({"slot": slot, "role": f"member {n}", "provider": values[f"{prefix}{n}_PROVIDER"],
                         "model": values.get(f"{prefix}{n}_MODEL", "(default)"),
                         "credential": credential(f"{prefix}{n}_", f"{op}_{n}" if op else str(n))})
    return rows


def verification(install):
    try:
        record = json.loads((install.runtime / "llm-verification.json").read_text())
    except (FileNotFoundError, ValueError):
        return None, {}
    return record.get("time"), {(r.get("slot"), r.get("role")): r for r in record.get("rows", [])}


DRAFT = "ai-draft.json"
TEST_RECORD = "ai-test.json"


def draft(install):
    return llm_entries.Draft(install, DRAFT)


def context(install, form=None):
    new = [i for i in (form or {}).get("new", "").split(",") if i]
    return llm_entries.Context(engine_facts.provider_list(install), read_env(install.llm_env_file),
                               install.settings().get("SYNEDARA_LLM_PROVIDER", ""),
                               install.state().get("codex_logins", []), draft(install), new)


def form_values(install):
    """The form as the install is configured: every LLM as an entry, the other LLM settings as lines."""
    settings, values = install.settings(), read_env(install.llm_env_file)
    form, _ = llm_entries.form_from_env(values, settings.get("SYNEDARA_LLM_PROVIDER", ""))
    form = {k: ("" if k.endswith("api_key") else v) for k, v in form.items()}  # credentials never in the form
    form["provider"] = settings.get("SYNEDARA_LLM_PROVIDER", "")
    extra = {k: v for k, v in values.items() if not llm_entries.owned(k) and not managed(k)}
    return {**form, "ai": settings.get("SYNEDARA_AI", "off"),
            "extra": "\n".join(f"{k}={SET if core_settings.SECRET_NAME.search(k) else v}" for k, v in extra.items())}


def last_test(install):
    try:
        job_id = json.loads((install.runtime / "console" / TEST_RECORD).read_text()).get("job")
    except (FileNotFoundError, ValueError):
        return None
    return jobs.status(install, job_id) if job_id else None


def current_setup(install, actions=""):
    """AI on or off, every configured LLM with its credential as set or not set and its last verification;
    `actions` (the test and its progress) close the section."""
    settings = install.settings()
    time_, results = verification(install)
    rows = ""
    for row in configured(install):
        result = results.get((row["slot"], row["role"]), {})
        if result and (result.get("provider"), result.get("model")) != (row["provider"], row["model"]):
            result = {"status": "not verified since the last change"}
        rows += (f'<tr><td>{escape(row["slot"].replace("_", " "))}</td><td>{escape(row["role"])}</td>'
                 f'<td>{escape(row["provider"])}</td><td>{escape(row["model"])}</td><td>{escape(row["credential"])}</td>'
                 f'<td>{escape(result.get("status", "not verified"))}</td><td>{escape(result.get("error", ""))}</td></tr>')
    rows = rows or '<tr><td colspan="7">AI is off: no LLM is configured.</td></tr>'
    on = settings.get("SYNEDARA_AI") == "on"
    return ('<section aria-labelledby="current"><h2 id="current">Current setup</h2>'
            f'<p>AI is <strong>{"on" if on else "off"}</strong>'
            + (f": provider {escape(settings.get('SYNEDARA_LLM_PROVIDER', ''))}." if on else
               ": agents store and recall; no facts, consolidation, reflect or knowledge pages.") + "</p>"
            '<div class="table"><table><caption>Configured LLMs' + (f", last tested {escape(time_)}" if time_ else ", not tested yet")
            + '</caption><thead><tr><th scope="col">Use</th><th scope="col">Position</th><th scope="col">Provider'
            '</th><th scope="col">Model</th><th scope="col">Credential</th><th scope="col">Last test</th>'
            f'<th scope="col">Error</th></tr></thead><tbody>{rows}</tbody></table></div>{actions}</section>')


def page(user, csrf, install, errors=None, values=None):
    """The AI page; `values` is a posted form shown again (after an error, Fetch models, Add or Remove)."""
    errors = errors or {}
    shown = values if values is not None else form_values(install)
    ctx = context(install, shown)
    listed = ctx.rows
    test = (f'<div class="actions"><form method="post" action="/ai/test">{pages.hidden(csrf)}<button type="submit" '
            'class="secondary">Test every LLM</button></form></div>' if configured(install) else "")
    test += pages.job_progress(last_test(install), "Test every LLM",
                               "Each LLM's result is in the table above.")
    _, providers_job = engine_facts.last_job(install)
    load = (f'<form method="post" action="/ai/providers">{pages.hidden(csrf)}<p>The provider list comes from the '
            "engine image" + ("." if listed is not None else ": load it before changing the provider.") + "</p>"
            "<button type=\"submit\" class=\"secondary\">" + ("Reload" if listed is not None else "Load")
            + " the engine's provider list</button></form>"
            + pages.job_progress(providers_job, "Loading the engine's provider list",
                                 "The list is loaded." if listed is not None else ""))
    try:
        entries = llm_entries.entries_of_form(shown)
    except SynedaraError as e:  # a changed hidden list: the stored setup again, with the reason
        errors, shown = {**errors, "ai": str(e)}, form_values(install)
        ctx, entries = context(install, shown), llm_entries.entries_of_form(shown)
    form = (f'<section><h2>Change</h2>{load}<form method="post" action="/ai" novalidate>{pages.hidden(csrf)}'
            '<button type="submit" name="action" value="preview" class="default-action" tabindex="-1" '
            'aria-hidden="true">Preview the change</button>'
            + pages.select("ai", "AI", [("off", "off: store and recall"), ("on", "on: facts, consolidation, reflect, "
                                                                                  "knowledge pages")],
                           shown.get("ai", "off"), error=errors.get("ai"))
            + llm_entries.entries_form(shown, entries, errors, listed, ctx)
            + pages.textarea("extra", "Further LLM settings (failover strategy, timeouts and the like)",
                             shown.get("extra", ""), error=errors.get("extra"),
                             hint="One KEY=VALUE per line; credentials show as <set>; remove a line to remove the "
                                  "setting. Each LLM's provider, model, credential, base URL and Codex login are set "
                                  "in its own fields above.")
            + '<div class="actions"><button type="submit" name="action" value="preview">Preview the change</button>'
              "</div></form></section>")
    return pages.layout("AI and models", current_setup(install, test) + form, user=user, csrf=csrf,
                        errors=errors, current="/ai")


def _comparable(rows, provider_rows):
    """Entries without a model the form prefills with the engine's default."""
    defaults = {r["name"]: r.get("default_model") or "" for r in provider_rows or []}
    return [(r["id"], r["provider"], "" if r["model"] == defaults.get(r["provider"]) else r["model"], r["base_url"])
            for r in rows]


def unchanged(form, before, provider_rows):
    """Does the form hold the stored entries? A base URL the form did not send (hidden for its provider) is not
    compared."""
    now = _comparable(llm_entries.entries_of_form(form), provider_rows)
    then = _comparable(before, provider_rows)
    if [r[0] for r in now] != [r[0] for r in then]:
        return False
    return all(a[:3] == b[:3] and (a[3] == b[3] or llm_entries.name(a[0], "base_url") not in form)
               for a, b in zip(now, then))


def typed_secrets(form):
    return any(form.get(llm_entries.name(i, f)) for i in llm_entries.form_ids(form) for f in ("api_key", "codex_auth"))


def check(form, install):
    """(plan, values, errors): the change as {set, llm, unset, codex, lines}, or the errors at the fields."""
    values = dict(form)
    values.pop("csrf", None)
    values["ai"] = form.get("ai", "off")
    errors = {}
    try:
        ctx = context(install, form)
        ids = llm_entries.form_ids(form)
    except SynedaraError as e:
        return None, form_values(install), {"ai": str(e)}
    stored = ctx.stored
    logins = ctx.logins
    if values["ai"] not in ("off", "on"):
        errors["ai"] = "SYNEDARA_AI must be off or on"
    try:
        extra = parse_lines(form.get("extra", ""))
        unknown = [k for k, v in extra.items() if v == SET and k not in stored]
        if unknown:
            raise SynedaraError(f"{', '.join(unknown)}: {SET} keeps a stored value, but none is stored; enter it")
        extra = {k: (stored[k] if v == SET else v) for k, v in extra.items()}
        if any(llm_entries.owned(k) or managed(k) for k in extra):
            raise SynedaraError("each LLM's provider, model, credential, base URL and Codex login are set on "
                                "their own, not as further settings")
        core_settings.validate_pass_through(extra, core_settings.LLM_PREFIXES, "further LLM settings")
    except SynedaraError as e:
        errors["extra"] = str(e)
        extra = None
    current_extra = {k: v for k, v in stored.items() if not llm_entries.owned(k) and not managed(k)}
    if values["ai"] == "off":
        before = llm_entries.from_env(stored, ctx.stored_primary)
        if typed_secrets(form) or (extra is not None and extra != current_extra) or \
                not unchanged(form, before, ctx.rows):
            errors["ai"] = "AI is off: the LLM settings are kept as they are. Turn AI on to change them."
    new, codex = {}, {}
    if values["ai"] == "on":
        env, codex, entry_errors = llm_entries.check(form, ctx)
        errors.update(entry_errors)
        if extra is not None:
            new = llm_entries.with_strategy({**extra, **env})
    if errors:
        if typed_secrets(form):
            llm_entries.keep_typed(form, ctx)  # never shown again, kept for the corrected form
        return None, values, errors
    settings = install.settings()
    provider = form.get("provider", "").strip().lower()
    lines = [f"SYNEDARA_AI: {settings.get('SYNEDARA_AI', '')} -> {values['ai']}"] \
        if settings.get("SYNEDARA_AI", "") != values["ai"] else []
    if values["ai"] == "on" and settings.get("SYNEDARA_LLM_PROVIDER", "") != provider:
        lines.append(f"SYNEDARA_LLM_PROVIDER: {settings.get('SYNEDARA_LLM_PROVIDER', '')} -> {provider}")
    current = {k: v for k, v in stored.items() if not managed(k)}
    changed = {k: v for k, v in new.items() if current.get(k) != v}
    removed = sorted(k for k in current if k not in new) if values["ai"] == "on" else []
    if values["ai"] == "on":  # a login whose LLM is gone, or no longer openai-codex, goes with it
        for key in sorted(logins):
            entry_id = llm_entries.make_id(*_login_entry(key))
            gone = entry_id not in ids or form.get(llm_entries.name(entry_id, "provider"), "").strip().lower() \
                != "openai-codex"
            if gone and key not in codex and llm.env_key(key) in stored:
                removed.append(llm.env_key(key))
    for key_name in sorted(changed):
        secret = core_settings.SECRET_NAME.search(key_name)
        lines.append(f"LLM setting {key_name}: " + ("added" if key_name not in current else
                                                    "changed" if secret else f"{current[key_name]} -> {changed[key_name]}"))
    lines += [f"LLM setting {k}: removed" for k in sorted(removed)]
    for key in sorted(codex):
        entry_label = llm_entries.label(llm_entries.make_id(*_login_entry(key)))
        lines.append(f"Codex login of {entry_label}: " + ("replaced" if key in logins else "added"))
    plan = {"set": [f"SYNEDARA_AI={values['ai']}"] + ([f"SYNEDARA_LLM_PROVIDER={provider}"]
                                                     if values["ai"] == "on" else []),
            "llm": changed, "unset": sorted(removed), "codex": codex, "lines": lines}
    return plan, values, {}


def _login_entry(key):
    """(slot, n) of a Codex login key: "" the primary, "2" member 2, "RETAIN_1" member 1 of retain."""
    op, n = llm.MEMBER.match(key).groups() if key else (None, "0")
    slot = next((s for s, (_, o, _) in llm_entries.SLOT.items() if o == (op or "")), "default")
    return slot, int(n)


def pending_path(install):
    return install.runtime / "console" / "ai-pending.json"


def save_pending(install, plan):
    """The previewed change under a new id (it replaces any earlier one); returns the id."""
    auth.folder(install)
    pending_id = secrets.token_urlsafe(16)
    write_text_atomic(pending_path(install), json.dumps({**plan, "id": pending_id, "created": time.time()}) + "\n",
                      0o600)
    return pending_id


def cancel(install):
    """The preview and every credential typed into the form are gone."""
    pending_path(install).unlink(missing_ok=True)
    draft(install).clear()


def apply(install, user, pending_id):
    """The previewed change with this id as a configure job; its inputs are deleted once the job has ended."""
    try:
        plan = json.loads(pending_path(install).read_text())
    except FileNotFoundError:
        raise SynedaraError("There is no change to apply; preview it first.")
    if plan.get("id") != pending_id or time.time() - plan.get("created", 0) > PENDING_SECONDS:
        raise SynedaraError("This preview is no longer the current one (a newer preview replaced it, or it expired); "
                            "preview the change again.")
    folder = auth.folder(install) / f"ai-input-{pending_id}"
    folder.mkdir(exist_ok=True)
    os.chmod(folder, 0o700)
    options = {"set": plan["set"], "leave_bank_diff": True}  # a bank edited in the admin UI never blocks it
    if plan["llm"]:
        write_env(folder / "llm.env", plan["llm"], header="From the AI page. Never print it.")
        options["llm_env"] = str(folder / "llm.env")
    if plan["unset"]:
        options["unset_llm_setting"] = plan["unset"]
    specs = []
    codex = plan.get("codex") or {}
    if isinstance(codex, str):  # a preview saved before every LLM had its own login: the primary's
        codex = {"": codex}
    for key, text in sorted(codex.items()):
        login = folder / llm.login_name(key)
        login.mkdir(exist_ok=True)
        os.chmod(login, 0o700)
        write_text_atomic(login / "auth.json", text, 0o600)
        specs.append(f"{key}={login}" if key else str(login))
    if specs:
        options["codex_login"] = specs
    job_id = jobs.start(install, {"command": ["configure"], "options": options}, user=user, cleanup=[folder])
    cancel(install)
    return job_id


def test(install, user):
    """The in-engine verification as a job, recorded so this page shows its progress and outcome."""
    job_id = jobs.start(install, {"command": ["llm", "verify"]}, user=user)
    auth.folder(install)
    write_text_atomic(install.runtime / "console" / TEST_RECORD, json.dumps({"job": job_id}) + "\n", 0o600)
    return job_id
