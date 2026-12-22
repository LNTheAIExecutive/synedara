"""The Banks page (guide Phase 7.5): the banks on Synedara's list, their full configuration in forms built from
the engine's own bank template schema, and every change previewed by the operations core before it is applied.

The banks file is the truth: the editor shows it, a change becomes a candidate banks file, `configure --preview`
lists its exact differences against the live banks (the lines `check` reports), and Apply runs `configure` with
that file, only while the banks file is still the one the preview started from. Webhook URLs, header and
parameter values are shown masked, as `bank export` masks them; an unchanged masked value keeps the stored one.
A webhook signing secret goes in a 0600 secrets file. A review's files are deleted when its Apply job ends, or
once it has expired.
"""
import json
import os
import re
import secrets
import shutil
import socket
import time
from html import escape
from urllib.parse import quote

from synedara_cli import banks as bankfile, settings as core_settings
from synedara_cli.api import Api
from synedara_cli.llm_engine import running_engine_image
from synedara_cli.util import SynedaraError, write_env, write_text_atomic
from . import auth, jobs, pages

REVIEW_SECONDS = 15 * 60
REVIEW_ID = re.compile(r"^[0-9a-f]{32}$")
MISSIONS = ("reflect_mission", "retain_mission", "observations_mission")
SECURITY = ("memory_defense", "mcp_enabled_tools", "audit_log_enabled", "llm_gemini_safety_settings")
RETRIEVAL = ("enable_graph_retrieval", "enable_reranking", "enable_temporal_retrieval", "enable_text_search")
GROUPS = (("Missions", lambda k: k in MISSIONS),
          ("Retain", lambda k: k.startswith("retain_") or k in ("store_document_text", "entity_labels",
                                                                 "entities_allow_free_form")),
          ("Observations", lambda k: k in ("enable_observations", "enable_auto_consolidation")
           or k.startswith("consolidation_") or "observation" in k),
          ("Reflect", lambda k: k.startswith("reflect_") or k.startswith("disposition_")),
          ("Recall", lambda k: k.startswith("recall_") or k in RETRIEVAL),
          ("Knowledge pages and mental models", lambda k: k.startswith(("knowledge_page_", "mental_model_"))),
          ("Security", lambda k: k in SECURITY))
VIEWS = (("home", ""), ("memories", "?view=data&subTab=world"), ("documents", "?view=documents"),
         ("knowledge pages", "?view=knowledge&knowledgeTab=pages"),
         ("mental models", "?view=knowledge&knowledgeTab=models"),
         ("configuration", "?view=profile&bankConfigTab=configuration"))
OUTSIDE = "not in the banks file"  # what check's notes say of live items and keys the file does not name
NAME_PROBLEM = "': name "  # how banks.entry_problems words a refused name ("bank 'x': name must ...")


# --- the engine's schema, cached per engine image ---------------------------------------------

def schema(install):
    path = install.runtime / "console" / "bank-schema.json"
    image = running_engine_image(install)
    try:
        cached = json.loads(path.read_text())
        if cached.get("image") == image and "BankTemplateConfig" in cached["schema"]["$defs"]:
            return cached["schema"]
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        pass
    found = Api.for_install(install).bank_template_schema()
    auth.folder(install)
    write_text_atomic(path, json.dumps({"image": image, "schema": found}) + "\n", 0o600)
    return found


def bank_keys(found):
    return found["$defs"]["BankTemplateConfig"]["properties"]


def kind(prop):
    types = [prop["type"]] if isinstance(prop.get("type"), str) else list(prop.get("type") or [])
    types += ["object" if o.get("$ref") else o.get("type") for o in prop.get("anyOf", []) if o.get("type") or
              o.get("$ref")]
    types = [t for t in types if t != "null"]
    if types == ["boolean"]:
        return "boolean"
    if types in (["integer"], ["number"]):
        return types[0]
    return "string" if types == ["string"] else "json"


def grouped(found):
    """(group, [keys]) in display order; a key no rule places is under Other (a new engine key needs no change)."""
    keys = sorted(bank_keys(found))
    groups, placed = [], set()
    for name, rule in GROUPS:
        members = [k for k in keys if k not in placed and rule(k)]
        placed |= set(members)
        groups.append((name, members))
    rest = [k for k in keys if k not in placed]
    if rest:
        groups.append(("Other", rest))
    return groups


# --- the list --------------------------------------------------------------------------------

def lan_base(install):
    settings = install.settings()
    return (settings.get("SYNEDARA_LAN_URL") or f"http://{socket.gethostname()}:{settings['SYNEDARA_LAN_PORT']}").rstrip("/")


def drift_of(install, bank_id):
    """(time, differences, outside, accepted) for a bank from the last `check` (last-check.json): differences are
    its failures; outside are live items and keys the banks file does not name (changes made only in the admin
    UI); None for all when there is no readable record."""
    try:
        record = json.loads((install.runtime / "last-check.json").read_text())
        findings = [f for f in record["findings"] if f["message"].startswith(f"bank {bank_id}: ")]
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None, None, None, None
    return (record.get("time"), [f["message"] for f in findings if f["level"] == "FAIL"],
            [f["message"] for f in findings if f["level"] != "FAIL" and OUTSIDE in f["message"]],
            [f["message"] for f in findings if f["message"].endswith("(accepted)")])


def links(install, bank_id):
    base = f"{lan_base(install)}/banks/{quote(bank_id, safe='')}"
    return " ".join(f'<a href="{escape(base + query)}" aria-label="{escape(bank_id)}: {escape(name)} in the admin UI">'
                    f"{escape(name)}</a>" for name, query in VIEWS)


def list_page(user, csrf, install):
    api = Api.for_install(install)
    rows = ""
    for bank in install.banks():
        try:
            stats = api.bank_stats(bank["id"])
            documents, memories = stats.get("total_documents", 0), stats.get("total_nodes", 0)
        except SynedaraError:
            documents = memories = "?"
        when, differences, outside, accepted = drift_of(install, bank["id"])
        if differences is None:
            drift = "not checked yet"
        else:
            parts = ([f"{len(differences)} difference{'s' if len(differences) != 1 else ''}"] if differences else [])
            parts += ([f"{len(outside)} change{'s' if len(outside) != 1 else ''} outside the file"] if outside else [])
            drift = ", ".join(parts) or (f"none ({len(accepted)} accepted)" if accepted else "none")
        rows += (f'<tr><th scope="row"><a href="/banks/edit/{escape(quote(bank["id"], safe=""))}">'
                 f'{escape(bank["id"])}</a></th><td>{escape(bank.get("name") or "")}</td>'
                 f'<td>{escape(bank.get("purpose") or "")}</td><td>{documents}</td>'
                 f'<td>{memories}</td><td>{escape(bank.get("page_trigger", "nightly"))}</td><td>{escape(drift)}</td>'
                 f'<td class="links">{links(install, bank["id"])} <a href="/banks/data/{escape(quote(bank["id"], safe=""))}" '
                 f'aria-label="{escape(bank["id"])}: data and documents">data and documents</a></td></tr>')
    body = ('<div class="actions top"><a class="button" href="/banks/new">Add a bank</a></div>'
            '<section><div class="table"><table><caption>Banks on the list (differences as found by the last check)</caption><thead><tr>'
            '<th scope="col">Bank</th><th scope="col">Name</th><th scope="col">Purpose</th>'
            '<th scope="col">Documents</th>'
            '<th scope="col">Memories</th><th scope="col">Knowledge pages</th><th scope="col">Differences</th>'
            f'<th scope="col">In the admin UI</th></tr></thead><tbody>{rows}</tbody></table></div></section>')
    return pages.layout("Banks", body, user=user, csrf=csrf, current="/banks")


# --- the keys of a banks entry, and the example file -----------------------------------------------

EXAMPLE_PATH = "/banks-example.json"
KEY_HELP = (
    ("id", "the bank's id, the only required key: letters, digits, '.', '_', '-', up to 64; it cannot change later."),
    ("name", "the bank's display name, as the admin UI and the assistants' bank list show it; without it the "
             "bank keeps its live name (a new bank's is its id)."),
    ("purpose", "one line that tells the connected agents what belongs in this bank."),
    ("mission", "what the bank is for; reflect answers with it in mind."),
    ("template", "Hindsight's bank template: \"bank\" settings (what to keep when storing, extraction mode), "
                 "\"mental_models\" (knowledge pages, need AI on) and \"directives\" (rules added to its prompts)."),
    ("webhooks", "addresses the engine calls after an event, such as retain.completed; \"secret_key\" names a "
                 "signing secret, which you set on the bank's page after the setup."),
    ("page_trigger", "nightly (the default) or manual: when the bank's knowledge pages are refreshed."),
)


def key_help(simple_lines):
    """What each key of a banks entry means, with the example file to download (one line per key)."""
    items = "".join(f"<li><code>{key}</code>: {escape(text)}</li>" for key, text in KEY_HELP)
    simple = ("<p>When the banks' data and configuration come from an existing Hindsight (a restore on the Backups "
              "page after the setup), the simple lines are enough: one <code>id: mission | purpose</code> per "
              "line. The restore brings each bank's settings, knowledge pages and directives.</p>"
              if simple_lines else
              "<p>When the bank's data and configuration will come from a restore of an existing Hindsight, the "
              "id, purpose and mission are enough: the restore brings its settings, knowledge pages and "
              "directives.</p>")
    return (f'<details><summary>What a bank entry holds</summary><ul>{items}</ul>{simple}'
            f'<p><a href="{EXAMPLE_PATH}" download>Download an example banks file</a> (one bank with only a '
            f'mission, one with every key).</p></details>')


# --- add ---------------------------------------------------------------------------------------

def add_page(user, csrf, install, values=None, errors=None):
    values, errors = values or {}, errors or {}
    starts = [("", "empty")] + [(f"copy:{b['id']}", f"the configuration of {b['id']}") for b in install.banks()] \
        + [("paste", "a template (paste it below)")]
    body = (key_help(simple_lines=False) + f'<form method="post" action="/banks/new" novalidate>{pages.hidden(csrf)}'
            + pages.field("bank_id", "Bank id", value=values.get("bank_id"), error=errors.get("bank_id"),
                          hint="Letters, digits, '.', '_', '-'; it cannot be changed later.")
            + pages.field("name", "Name (shown in the admin UI and to the assistants)", value=values.get("name"),
                          error=errors.get("name"), hint="Optional; without it the bank's name is its id.")
            + pages.field("purpose", "Purpose (one line for the agents' bank table)", value=values.get("purpose"),
                          error=errors.get("purpose"))
            + pages.textarea("mission", "Mission (what reflect is for)", values.get("mission", ""),
                             error=errors.get("mission"), rows=3)
            + pages.select("start", "Start from", starts, values.get("start", ""), error=errors.get("start"))
            + pages.textarea("template", "Template (when pasting one)", values.get("template", ""),
                             error=errors.get("template"), hint="A bank template manifest: the \"template\" part of "
                                                                "a banks entry, as in the example file.")
            + '<button type="submit">Preview</button></form>')
    return pages.layout("Add a bank", body, user=user, csrf=csrf, errors=errors, current="/banks")


def check_add(form, install):
    values = {k: form.get(k, "") for k in ("bank_id", "name", "purpose", "mission", "start", "template")}
    entry = {"id": values["bank_id"].strip()}
    for key in ("name", "purpose", "mission"):
        if values[key].strip():
            entry[key] = values[key].strip()
    errors = {}
    start = values["start"]
    if start.startswith("copy:"):
        source = next((b for b in install.banks() if b["id"] == start[5:]), None)
        if source is None:
            errors["start"] = f"{start[5:]} is not on the list"
        elif source.get("template"):
            template = json.loads(json.dumps(source["template"]))
            if entry.get("mission") and isinstance(template.get("bank"), dict):
                template["bank"].pop("reflect_mission", None)  # the new mission replaces the copied one
            entry["template"] = template
    elif start == "paste":
        try:
            entry["template"] = json.loads(values["template"])
        except ValueError as e:
            errors["template"] = f"not JSON: {e}"
    banks = install.banks() + [entry]
    if not errors:
        try:
            core_settings.validate_banks(banks)
            found = bankfile.unknown_keys(bankfile.desired_manifest(entry) or {}, schema(install))
            if found:
                raise SynedaraError("; ".join(found))
        except SynedaraError as e:
            text = str(e)
            errors["bank_id" if "bank id" in text or "listed twice" in text else
                   "name" if NAME_PROBLEM in text else "template"] = text
    return banks, entry["id"], values, errors


# --- the editor --------------------------------------------------------------------------------

def masked_hooks(hooks):
    """Webhooks as shown: URL, header and parameter values masked (services carry secrets in them)."""
    shown = []
    for hook in hooks:
        item = {**hook, "url": bankfile.shown_url(hook["url"])}
        config = hook.get("http_config")
        if isinstance(config, dict):  # only the parts it has, so an unchanged form reads back unchanged
            item["http_config"] = {**config, **{part: {name: bankfile.REDACTED for name in config[part]}
                                                for part in ("headers", "params") if isinstance(config.get(part), dict)}}
        shown.append(item)
    return shown


def unmasked_hooks(hooks, stored):
    """The submitted webhooks with every unchanged masked URL, header or parameter value given back its stored
    value; a masked value with nothing stored behind it is refused."""
    by_shown = {bankfile.shown_url(h["url"]): h for h in stored}
    result = []
    for hook in hooks:
        if not isinstance(hook, dict):
            raise SynedaraError("every webhook must be an object")
        original = by_shown.get(hook.get("url"))
        item = {**hook, "url": original["url"] if original else hook.get("url")}
        config = item.get("http_config")
        if isinstance(config, dict):
            stored_config = (original or {}).get("http_config") or {}
            for part in ("headers", "params"):
                values = config.get(part)
                if isinstance(values, dict):
                    kept = {}
                    for name, value in values.items():
                        if value == bankfile.REDACTED:
                            if name not in (stored_config.get(part) or {}):
                                raise SynedaraError(f"webhook {hook.get('url')}: {part} {name} is masked but no value is "
                                                    "stored for it; enter it")
                            value = stored_config[part][name]
                        kept[name] = value
                    config = {**config, part: kept}
            item["http_config"] = config
        result.append(item)
    return result


def editor_page(user, csrf, install, bank_id, errors=None, values=None):
    errors = errors or {}
    entry = next(b for b in install.banks() if b["id"] == bank_id)
    found = schema(install)
    props = bank_keys(found)
    template = entry.get("template") or {}
    config = dict(template.get("bank") or {})
    if entry.get("mission"):
        config["reflect_mission"] = entry["mission"]  # the entry's mission wins over the template's (desired_manifest)
    shown = values or {}
    path = f"/banks/edit/{quote(bank_id, safe='')}"
    sections = []
    for group, keys in grouped(found):
        fields = ""
        for key in keys:
            prop, name = props[key], f"bank.{key}"
            value = shown.get(name, config.get(key))
            hint = prop.get("description", "")
            if kind(prop) == "boolean":
                current = "" if value in (None, "") else str(value).lower()
                fields += pages.select(name, key, [("", "not set in the banks file"), ("true", "true"),
                                                   ("false", "false")], current, error=errors.get(name), hint=hint)
            elif kind(prop) == "json":
                text = value if isinstance(value, str) and name in shown else (
                    "" if value is None else json.dumps(value, indent=2))
                fields += pages.textarea(name, key + " (JSON)", text, error=errors.get(name), hint=hint, rows=3)
            elif key in MISSIONS:
                fields += pages.textarea(name, key, "" if value is None else str(value), error=errors.get(name),
                                         hint=hint, rows=3)
            else:
                fields += pages.field(name, key, value="" if value is None else str(value), error=errors.get(name),
                                      hint=hint)
        if group == "Knowledge pages and mental models":
            fields += pages.textarea("mental_models", "mental_models (JSON list)",
                                     shown.get("mental_models", json.dumps(template.get("mental_models") or [], indent=2)),
                                     error=errors.get("mental_models"), hint="Removing an item removes it from the "
                                                                             "bank too (listed in the preview).")
        sections.append(f"<fieldset><legend>{escape(group)}</legend>{fields}</fieldset>")
        if group == "Knowledge pages and mental models":
            sections.append("<fieldset><legend>Directives</legend>" + pages.textarea(
                "directives", "directives (JSON list)",
                shown.get("directives", json.dumps(template.get("directives") or [], indent=2)),
                error=errors.get("directives"), hint="Removing an item removes it from the bank too.") + "</fieldset>")
            sections.append("<fieldset><legend>Webhooks</legend>" + pages.textarea(
                "webhooks", "webhooks (JSON list)",
                shown.get("webhooks", json.dumps(masked_hooks(entry.get("webhooks") or []), indent=2)),
                error=errors.get("webhooks"), hint="URLs, header and parameter values are shown masked; an unchanged "
                                                   "masked value keeps the stored one.") + "</fieldset>")
    general = (pages.field("name", "Name", value=shown.get("name", entry.get("name", "")), error=errors.get("name"),
                           hint="Shown in the admin UI and to the assistants. Cleared: the banks file no longer "
                                "names it, and the live name stays as it is.")
               + pages.field("purpose", "Purpose", value=shown.get("purpose", entry.get("purpose", "")),
                             error=errors.get("purpose"))
               + pages.select("page_trigger", "Knowledge pages refresh", [("nightly", "nightly (guard)"),
                                                                          ("manual", "manual only")],
                              shown.get("page_trigger", entry.get("page_trigger", "nightly")),
                              error=errors.get("page_trigger")))
    form_error = (f'<p class="error" id="bank-form">{escape(errors["bank-form"])}</p>'
                  if errors.get("bank-form") else "")
    form = (f'<section><h2>Configuration</h2>{form_error}<p>A cleared field (or "not set in the banks file") takes the '
            "setting out of the banks file and resets it on the bank: the engine's default applies. Removing a "
            "mental model, directive or webhook removes it from the bank. The preview lists each.</p>"
            f'<form method="post" action="{escape(path)}" novalidate>'
            f'{pages.hidden(csrf)}<input type="hidden" name="mode" value="form">{general}{"".join(sections)}'
            '<div class="actions sticky"><button type="submit">Preview the change</button></div></form></section>')
    raw = (f'<section><h2>As raw JSON</h2><form method="post" action="{escape(path)}" novalidate>{pages.hidden(csrf)}'
           '<input type="hidden" name="mode" value="raw">'
           + pages.textarea("raw", "The bank's template (manifest)", shown.get("raw", json.dumps(template, indent=2)),
                            error=errors.get("raw"), rows=12,
                            hint="Purpose, knowledge-page policy and webhooks are kept as they are. When the bank "
                                 "has a mission line, it takes the value of bank.reflect_mission (the two must "
                                 "agree).")
           + '<button type="submit">Preview the change</button></form></section>')
    keys = sorted({h["secret_key"] for h in entry.get("webhooks") or [] if h.get("secret_key")})
    secret_form = (f'<section><h2>Webhook signing secrets</h2><form method="post" action="{escape(path)}" novalidate>'
                   f'{pages.hidden(csrf)}<input type="hidden" name="mode" value="secrets">'
                   + "".join(pages.field(f"secret.{k}", k, kind="password", error=errors.get(f"secret.{k}"),
                                         hint="set: enter a new value to replace it") for k in keys)
                   + pages.field("new_secret_name", "New secret: its name", value=shown.get("new_secret_name"),
                                 error=errors.get("new_secret_name"),
                                 hint=f"{bankfile.WEBHOOK_SECRET_PREFIX}…; name it in a webhook's secret_key afterwards.")
                   + pages.field("new_secret_value", "New secret: its value", kind="password",
                                 error=errors.get("new_secret_value"))
                   + '<button type="submit">Preview the change</button></form></section>')
    when, differences, outside, _ = drift_of(install, bank_id)
    drift = ""
    if differences or outside:
        items = "".join(f"<li>{escape(line)}</li>" for line in (differences or []) + (outside or []))
        drift = (f"<section><h2>Changes found by the last check ({escape(when or '')})</h2><ul>{items}</ul>"
                 "<p>Keep writes the live values into the banks file. Revert applies the banks file again: settings "
                 "it does not name go back to the engine's defaults, and mental models, directives and webhooks it "
                 "does not name are removed. Both show what will change first. The list refreshes at the next "
                 'check.</p><div class="actions">'
                 f'<form method="post" action="{escape(path)}/keep">{pages.hidden(csrf)}<button type="submit" '
                 'class="secondary">Keep the live values</button></form>'
                 f'<form method="post" action="{escape(path)}/revert">{pages.hidden(csrf)}<button type="submit" '
                 'class="secondary">Revert to the banks file</button></form></div></section>')
    remove = (f'<section><h2>Remove</h2><form method="post" action="{escape(path)}/unlist">{pages.hidden(csrf)}'
              '<p>Off the list: its data is kept, and nothing can write it any more.</p>'
              '<button type="submit" class="danger">Remove from the list</button></form>'
              f'<form method="post" action="{escape(path)}/delete" novalidate>{pages.hidden(csrf)}'
              + delete_text(bank_id)
              + pages.field("confirm_id", f"Type {bank_id} to confirm", error=errors.get("confirm_id"))
              + '<button type="submit" class="danger solid">Delete the bank and all its data</button></form></section>')
    data_link = (f'<p><a href="/banks/data/{escape(quote(bank_id, safe=""))}">Data and documents of '
                 f"{escape(bank_id)}</a></p>")
    return pages.layout(f"Bank {bank_id}", f"<p>In the admin UI: {links(install, bank_id)}</p>" + data_link + drift
                        + form + raw
                        + secret_form + remove, user=user, csrf=csrf, errors=errors, current="/banks")


def delete_text(bank_id):
    return (f"<p><strong>Deleting {escape(bank_id)} destroys ALL its memories, documents and knowledge pages.</strong> "
            "A full data export is taken first and its location shown; if the export fails, nothing is deleted.</p>")


def parse_field(prop, text):
    """A form value by the schema type; an empty field leaves the key out of the banks file (the edit then resets
    it live, see check_edit). An empty text cannot be expressed."""
    if text.strip() == "":
        return None
    if kind(prop) == "boolean":
        if text.strip() not in ("true", "false"):
            raise SynedaraError("true or false")
        return text.strip() == "true"
    if kind(prop) == "integer":
        try:
            return int(text.strip())
        except ValueError:
            raise SynedaraError("a whole number")
    if kind(prop) == "number":
        try:
            return int(text.strip()) if text.strip().lstrip("-").isdigit() else float(text.strip())
        except ValueError:
            raise SynedaraError("a number")
    if kind(prop) == "string":
        return text
    try:
        return json.loads(text)
    except ValueError as e:
        raise SynedaraError(f"not JSON: {e}")


def one_line(value):
    return "\n" not in value and "\r" not in value


def named(items, key):
    return {item.get(key) for item in items or [] if isinstance(item, dict)}


def check_edit(form, install, bank_id):
    """(banks, prune, secrets, values, errors) for the editor's form, raw JSON, or webhook secrets."""
    banks = install.banks()
    entry = next(b for b in banks if b["id"] == bank_id)
    mode = form.get("mode", "form")
    errors, values, prune, new_secrets = {}, dict(form), [], {}
    carried = ("name", "purpose", "page_trigger", "webhooks", "mission")
    new = {"id": bank_id, **{k: entry[k] for k in carried if k in entry}}
    old_template = entry.get("template") or {}
    if mode == "secrets":
        allowed = {h["secret_key"] for h in entry.get("webhooks") or []
                   if bankfile.WEBHOOK_SECRET_NAME.match(str(h.get("secret_key") or ""))}
        for key in allowed:
            if form.get(f"secret.{key}"):
                if not one_line(form[f"secret.{key}"]):
                    errors[f"secret.{key}"] = "a secret is a single line"
                else:
                    new_secrets[key] = form[f"secret.{key}"]
        name, value = form.get("new_secret_name", "").strip(), form.get("new_secret_value", "")
        if name or value:
            if not bankfile.WEBHOOK_SECRET_NAME.match(name):
                errors["new_secret_name"] = (f"a webhook signing secret's name is {bankfile.WEBHOOK_SECRET_PREFIX} "
                                             "followed by letters, digits and _")
            elif not value:
                errors["new_secret_value"] = "enter the secret's value"
            elif not one_line(value):
                errors["new_secret_value"] = "a secret is a single line"
            else:
                new_secrets[name] = value
        if not new_secrets and not errors:
            errors[f"secret.{sorted(allowed)[0]}" if allowed else "new_secret_name"] = \
                "Enter a new value for at least one secret."
        return banks, prune, new_secrets, values, errors
    if mode == "raw":
        try:
            template = json.loads(form.get("raw", ""))
            if not isinstance(template, dict):
                raise ValueError("expected a JSON object")
        except ValueError as e:
            return banks, prune, new_secrets, values, {"raw": f"not a template: {e}"}
        new["template"] = template
        reflect = template.get("bank", {}).get("reflect_mission") if isinstance(template.get("bank"), dict) else None
        if "mission" in entry and isinstance(reflect, str):
            new["mission"] = reflect
    else:
        props = bank_keys(schema(install))
        config = {}
        for key, prop in props.items():
            try:
                value = parse_field(prop, form.get(f"bank.{key}", ""))
            except SynedaraError as e:
                errors[f"bank.{key}"] = f"{key}: {e}"
                continue
            if value is not None:
                config[key] = value
        old_bank = old_template.get("bank") or {}
        if "mission" in entry:  # shown as reflect_mission; it stays the entry's mission line
            mission = config.pop("reflect_mission", None)
            if mission is None and entry["mission"] == "":
                pass  # an empty mission line sets nothing; it stays as it was
            elif mission is None:
                new.pop("mission")
            else:
                new["mission"] = mission
                if "reflect_mission" in old_bank:
                    config["reflect_mission"] = mission  # both places must agree (banks.entry_problems)
        template = {k: v for k, v in old_template.items() if k not in ("bank", "mental_models", "directives")}
        if config:
            template["bank"] = config
        for key in ("mental_models", "directives"):
            try:
                items = json.loads(form.get(key, "[]") or "[]")
                if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                    raise ValueError("expected a JSON list of objects")
            except ValueError as e:
                errors[key] = f"{key}: {e}"
                continue
            if items or key in old_template:
                template[key] = items
        if set(template) - {"version"} or "template" in entry:
            new["template"] = template
        else:
            new.pop("template", None)
        try:
            hooks = json.loads(form.get("webhooks", "[]") or "[]")
            if not isinstance(hooks, list):
                raise ValueError("expected a JSON list")
            hooks = unmasked_hooks(hooks, entry.get("webhooks") or [])
            new.pop("webhooks", None)
            if hooks or "webhooks" in entry:
                new["webhooks"] = hooks
        except (ValueError, SynedaraError) as e:
            errors["webhooks"] = f"webhooks: {e}"
        for key in ("name", "purpose"):
            if form.get(key, "").strip():
                new[key] = form[key].strip()
            else:
                new.pop(key, None)
        trigger = form.get("page_trigger", "nightly")
        if trigger != "nightly" or "page_trigger" in entry:
            new["page_trigger"] = trigger
        else:
            new.pop("page_trigger", None)
    if errors:
        return banks, prune, new_secrets, values, errors
    banks = [new if b["id"] == bank_id else b for b in banks]
    try:
        core_settings.validate_banks(banks)
        found = bankfile.unknown_keys(bankfile.desired_manifest(new) or {}, schema(install))
        if found:
            raise SynedaraError("; ".join(found))
    except SynedaraError as e:
        text = str(e)
        return banks, prune, new_secrets, values, {"name" if mode == "form" and NAME_PROBLEM in text else
                                                   "raw" if mode == "raw" else "bank-form": text}
    new_template = new.get("template") or {}
    settings = [(bankfile.desired_manifest(e) or {}).get("bank") or {} for e in (entry, new)]
    removed = (set(settings[0]) - set(settings[1])
               | (named(old_template.get("mental_models"), "id") - named(new_template.get("mental_models"), "id"))
               | (named(old_template.get("directives"), "name") - named(new_template.get("directives"), "name"))
               | (named(entry.get("webhooks"), "url") - named(new.get("webhooks"), "url")))
    if removed:
        prune = [bank_id]
    return banks, prune, new_secrets, values, {}


# --- review: a preview job, then Apply ---------------------------------------------------------------

def sweep(install):
    """Reviews that expired (their preview job ended) or whose record is gone: their files, which may hold
    credentials, are deleted unless a running job still reads them."""
    folder = install.runtime / "console"
    for record_path in folder.glob("banks-review-*.json"):
        try:
            record = json.loads(record_path.read_text())
            if time.time() - record["created"] <= REVIEW_SECONDS or running(install, record.get("preview_job")):
                continue
        except (OSError, ValueError, KeyError, TypeError):
            pass
        record_path.unlink(missing_ok=True)
    for claim in folder.glob("banks-review-*.json.applying"):
        try:
            if time.time() - claim.stat().st_mtime > REVIEW_SECONDS:  # an Apply that never got its job started
                claim.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
    for inputs in folder.glob("banks-input-*"):
        record = folder / f"banks-review-{inputs.name[len('banks-input-'):]}.json"
        claimed = record.with_name(record.name + ".applying")
        if not record.exists() and not claimed.exists() and not applying(install, inputs):
            shutil.rmtree(inputs, ignore_errors=True)


def running(install, job_id):
    try:
        job = jobs.status(install, job_id) if job_id else None
    except SynedaraError:
        return False
    return bool(job) and job["status"] == "running"


def applying(install, inputs):
    """A running Apply job still reads these inputs (its own cleanup deletes them when it ends)."""
    for path in (install.runtime / "console" / "jobs").glob("*.json"):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if str(inputs) in (record.get("cleanup") or []) and running(install, path.stem):
            return True
    return False


def start_review(install, user, digest, banks, prune=(), new_secrets=None):
    """Write the candidate inputs under a new review id and run `configure --preview` with them. `digest` is the
    banks file the candidate was built from, taken before it was read. The record is written first, so a sweep
    never takes the inputs of a review being started."""
    sweep(install)
    review_id = secrets.token_hex(16)
    record_path = auth.folder(install) / f"banks-review-{review_id}.json"
    folder = install.runtime / "console" / f"banks-input-{review_id}"
    options = {"banks_file": str(folder / "banks.json")}
    if prune:
        options["remove_unlisted_items"] = list(prune)
    if new_secrets:
        options["secrets_file"] = str(folder / "secrets.env")
    record = {"created": time.time(), "options": options, "folder": str(folder), "preview_job": None,
              "banks_digest": digest}
    write_text_atomic(record_path, json.dumps(record) + "\n", 0o600)
    try:
        folder.mkdir()
        os.chmod(folder, 0o700)
        write_text_atomic(folder / "banks.json", json.dumps(banks, indent=2) + "\n", 0o600)
        if new_secrets:
            write_env(folder / "secrets.env", new_secrets, header="From the Banks page. Never print it.")
        record["preview_job"] = jobs.start(install, {"command": ["configure"], "options": {**options, "preview": True}},
                                           user=user)
    except BaseException:
        record_path.unlink(missing_ok=True)
        shutil.rmtree(folder, ignore_errors=True)
        raise
    write_text_atomic(record_path, json.dumps(record) + "\n", 0o600)
    return review_id


def review_record(install, review_id):
    if not REVIEW_ID.match(review_id or ""):
        return None
    try:
        record = json.loads((install.runtime / "console" / f"banks-review-{review_id}.json").read_text())
    except (FileNotFoundError, ValueError):
        return None
    return record if time.time() - record.get("created", 0) <= REVIEW_SECONDS else None


APPLY_NOTE = (f"Nothing is changed until you press Apply. This review stays open for {REVIEW_SECONDS // 60} minutes; "
              "after that, preview the change again.")


def review_of_job(install, job_id):
    """The open review whose preview `job_id` is, as its page's path, or None."""
    for record_path in (install.runtime / "console").glob("banks-review-*.json"):
        review_id = record_path.name[len("banks-review-"):-len(".json")]
        record = review_record(install, review_id)
        if record and record.get("preview_job") == job_id:
            return f"/banks/review/{review_id}"
    return None


def review_page(user, csrf, install, review_id):
    record = review_record(install, review_id)
    if record is None:
        return 404, pages.message_page("Not found", "This review is no longer open: preview the change again.",
                                       user=user, csrf=csrf)
    note = f"<p>{escape(APPLY_NOTE)}</p>"
    job = jobs.status(install, record["preview_job"]) if record.get("preview_job") else None
    if job is None:  # start_review records the job before it redirects here: its files are gone
        body = ('<p class="error" role="alert">The preview of this change is no longer available: preview the change '
                'again.</p><p><a href="/banks">Back to the banks</a></p>')
        return 200, pages.layout("Review the change", body, user=user, csrf=csrf, current="/banks")
    if job["status"] == "running":
        # console.js follows the job and reloads this page when it ends: then it shows the changes and Apply.
        body = note + pages.job_progress(job, "Preview of the change")
        return 200, pages.layout("Review the change", body, user=user, csrf=csrf, current="/banks")
    result = job.get("result") or {}
    if job["status"] != "ok":
        body = (f'<p class="error">The preview found a problem: {escape(result.get("error") or job["status"])}</p>'
                '<p><a href="/banks">Back to the banks</a></p>')
        return 200, pages.layout("Review the change", body, user=user, csrf=csrf, current="/banks")
    return 200, pages.confirm_page(user, csrf, "Review the change", result.get("preview") or [], {}, [],
                                   action=f"/banks/review/{review_id}/apply", note=APPLY_NOTE)


def apply_review(install, user, review_id):
    """One Apply per review: the record is claimed by an atomic rename. configure itself refuses, under the install
    lock, when the banks file is no longer the one the preview started from (another Apply landed first)."""
    closed = SynedaraError("This review is no longer open (applied, or older than 15 minutes): preview it again.")
    if review_record(install, review_id) is None:
        raise closed
    path = install.runtime / "console" / f"banks-review-{review_id}.json"
    claimed = path.with_name(path.name + ".applying")
    try:
        os.rename(path, claimed)
    except FileNotFoundError:
        raise closed
    os.utime(claimed)  # the claim's age is the Apply's, for the sweep
    try:
        record = json.loads(claimed.read_text())
        if record.get("banks_digest") != bankfile.file_digest(install.banks_file):
            shutil.rmtree(record["folder"], ignore_errors=True)
            raise SynedaraError("The banks changed after this preview (another change was applied): preview the "
                                "change again, so it starts from the current banks.")
        options = {**record["options"], "accept_bank_diff": True, "if_banks_unchanged": record["banks_digest"]}
        return jobs.start(install, {"command": ["configure"], "options": options}, user=user,
                          cleanup=[record["folder"]])
    finally:
        claimed.unlink(missing_ok=True)  # the started job's cleanup protects the inputs from here on


def keep_page(user, csrf, install, bank_id):
    """Keep: the live values into the banks file (`bank adopt`), after listing what it takes over."""
    when, differences, outside, _ = drift_of(install, bank_id)
    lines = [f"banks file: takes the live value of {line}" for line in (differences or []) + (outside or [])] \
        or [f"bank {bank_id}: the banks file takes the live configuration (the last check found no difference)"]
    return pages.confirm_page(user, csrf, f"Keep the live configuration of {bank_id}?", lines,
                              {"command": ["bank", "adopt"], "options": {"bank_id": bank_id}}, [])


def default_bank_problem(install, bank_id):
    settings = install.settings()
    if settings.get("SYNEDARA_ACCESS") == "online" and settings.get("SYNEDARA_MCP_DEFAULT_BANK") == bank_id:
        return (f"{bank_id} is the default bank for web assistants (SYNEDARA_MCP_DEFAULT_BANK): choose another one on "
                "the Access page first")
    return None
