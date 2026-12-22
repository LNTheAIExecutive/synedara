"""The banks file: entries, their full configuration, and how it reaches the engine (guide Phase 6.1).

A `banks` entry is {id, name?, mission?, template?, webhooks?, page_trigger?, purpose?}:
  name          the bank's display name; the manifest has none, so it is read from the bank list and set with
                `PATCH /v1/default/banks/{id}` (api/http.py:5982, 8317 at v1.3.0). A new bank's name is its id
  template      upstream's bank template manifest (BankTemplateManifest, api/http.py:4194 at v1.1.0),
                inline or as a path relative to the banks file; stored inline in the runtime banks.json
  mission       shorthand for template.bank.reflect_mission; both given and different is refused
  webhooks      [{url, event_types?, enabled?, http_config?, secret_key?}], matched by URL; the manifest
                has none. secret_key names a SYNEDARA_WEBHOOK_SECRET_* value in the runtime secrets.env
  page_trigger  nightly | manual (guard, Phase 6.4)
  purpose       one line for agent instructions (Phase 6.7)

The engine applies a manifest with `POST /v1/default/banks/{id}/import` and returns a bank's with
`GET .../export`. Sections a manifest omits stay as they are, and nothing missing from it is deleted
(api/http.py:4353-4545). Synedara imports only the parts that differ from the live bank, after showing them.
"""
import hashlib
import ipaddress
import json
import re
import socket
import urllib.parse
from pathlib import Path

from .util import SynedaraError, asked, from_console, info, record_change, warn

ENTRY_KEYS = ("id", "name", "mission", "template", "webhooks", "page_trigger", "purpose")
# The one example banks file: the docs link it, the Console offers it as a download, a test validates it.
EXAMPLE = Path(__file__).resolve().parents[2] / "docs" / "examples" / "banks.json"
EXAMPLE_HINT = ("see the example banks file docs/examples/banks.json (the Console's setup wizard and Add a bank "
                "page offer it as a download)")
# Keys other tools use for what a banks entry calls otherwise.
KEY_INSTEAD = {"bank_id": "id", "bankId": "id", "bank": "id", "display_name": "name", "title": "name",
               "manifest": "template",
               "config": "template", "description": "purpose", "reflect_mission": "mission", "webhook": "webhooks",
               "trigger": "page_trigger"}
WEBHOOK_KEYS = ("url", "event_types", "enabled", "http_config", "secret_key")
PAGE_TRIGGERS = ("nightly", "manual")
WEBHOOK_SECRET_PREFIX = "SYNEDARA_WEBHOOK_SECRET_"
WEBHOOK_SECRET_NAME = re.compile(r"^SYNEDARA_WEBHOOK_SECRET_[A-Za-z0-9_]+$")
MANIFEST_VERSION = "1"
# Upstream WebhookHttpConfig defaults (hindsight_api/webhooks/models.py:109-115 at v1.3.0). A PATCH
# replaces http_config as a whole, so the file's value is compared with these filled in.
WEBHOOK_HTTP_DEFAULTS = {"method": "POST", "timeout_seconds": 30, "headers": {}, "params": {}}
REDACTED = "<redacted>"
# Upstream WebhookEventType (webhooks/models.py:10-14 at v1.3.0). The engine stores any text there and never
# delivers a misspelt type, so other values are refused.
WEBHOOK_EVENT_TYPES = ("consolidation.completed", "retain.completed", "memory_defense.triggered",
                       "mental_model.refreshed")
# Per-bank settings upstream renamed and still takes under the old name, exporting both and preferring the new
# one (engine/bank_templates.py:192-206, 300-307 at v1.3.0): compared as one setting, under the new name.
RENAMED_CONFIG = {"knowledge_page_default_trigger": "page_default_trigger"}
WEBHOOK_METHODS = ("GET", "POST")
ALLOWED_HOSTS_SETTING = "HINDSIGHT_API_WEBHOOK_ALLOWED_HOSTS"


def file_digest(path):
    """SHA-256 of a banks file as it is on disk; "" when there is none."""
    path = Path(path)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def shown_url(url):
    """A webhook URL as printed: services carry secrets in the path or query, so only the scheme and
    host are shown, with a fingerprint that tells URLs apart."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or "?"
    except ValueError:
        parts, host = None, "?"
    scheme = parts.scheme if parts and parts.scheme else "?"
    host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host}/<redacted:{hashlib.sha256(url.encode()).hexdigest()[:8]}>"


def _url_problems(url):
    """The registration-time syntax checks of upstream's url_guard (webhooks/url_guard.py:139-155)."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return ["invalid webhook URL: contains non-printable characters"]
    try:
        parts = urllib.parse.urlsplit(url)
        host, _ = parts.hostname, parts.port
    except ValueError as e:
        return [f"invalid webhook URL: {e}"]
    if parts.scheme not in ("http", "https"):
        return [f"webhook URL scheme must be http or https, got {parts.scheme or 'empty'!r}"]
    if not host:
        return ["webhook URL must include a host"]
    return []


# --- the file ----------------------------------------------------------------------------

def load_file(path):
    """Read a banks file; template paths are read relative to it and stored inline."""
    path = Path(path)
    try:
        banks = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise SynedaraError(f"cannot read banks file {path}: {e}")
    if not isinstance(banks, list) or not all(isinstance(b, dict) for b in banks):
        raise SynedaraError(f"{path}: expected a JSON list of bank entries ({{\"id\": ..., ...}})")
    loaded = []
    for bank in banks:
        bank = dict(bank)
        if isinstance(bank.get("template"), str):
            template_path = (path.parent / bank["template"]).resolve()
            try:
                bank["template"] = json.loads(template_path.read_text())
            except (OSError, json.JSONDecodeError) as e:
                raise SynedaraError(f"bank {bank.get('id')!r}: cannot read template {template_path}: {e}")
        loaded.append(bank)
    return loaded


def merge_mission(banks, bank_id, mission):
    """`--bank ID=MISSION`: add the bank, or set the mission of a listed one (its other keys kept)."""
    for bank in banks:
        if bank.get("id") == bank_id:
            bank["mission"] = mission
            return banks
    return banks + [{"id": bank_id, "mission": mission}]


def entry_problems(bank):
    """Structural problems of one entry (the id itself is checked by settings.validate_banks)."""
    bank_id = bank.get("id")
    problems = [f"bank {bank_id!r}: unknown key {k!r} ("
                + (f"use {KEY_INSTEAD[k]!r} instead; " if k in KEY_INSTEAD else "")
                + f"allowed: {', '.join(ENTRY_KEYS)})" for k in bank if k not in ENTRY_KEYS]
    for key in ("mission", "purpose"):
        if not isinstance(bank.get(key, ""), str):
            problems.append(f"bank {bank_id!r}: {key} must be text")
        elif any(ord(c) < 32 and c not in "\t\n\r" or ord(c) == 127 for c in bank.get(key, "")):
            problems.append(f"bank {bank_id!r}: {key} must not contain control characters")
    if "name" in bank:
        name = bank["name"]
        if not isinstance(name, str):
            problems.append(f"bank {bank_id!r}: name must be text")
        elif not name.strip():
            problems.append(f"bank {bank_id!r}: name must not be empty (leave the key out to keep the live name)")
        elif "\n" in name or "\r" in name:
            problems.append(f"bank {bank_id!r}: name must be one line")
        elif any(ord(c) < 32 or ord(c) == 127 for c in name):
            problems.append(f"bank {bank_id!r}: name must not contain control characters")
    if isinstance(bank.get("purpose"), str) and len(bank["purpose"].strip().splitlines()) > 1:
        problems.append(f"bank {bank_id!r}: purpose must be one line (it is a row of the agents' bank table)")
    if bank.get("page_trigger", "nightly") not in PAGE_TRIGGERS:
        problems.append(f"bank {bank_id!r}: page_trigger must be one of {', '.join(PAGE_TRIGGERS)}")
    template = bank.get("template")
    if template is not None:
        if not isinstance(template, dict):
            problems.append(f"bank {bank_id!r}: template must be a manifest object or a file path")
        else:
            if template.get("bank") is not None and not isinstance(template["bank"], dict):
                problems.append(f"bank {bank_id!r}: template bank must be an object")
            config = template.get("bank") if isinstance(template.get("bank"), dict) else {}
            reflect = config.get("reflect_mission")
            if bank.get("mission") and reflect is not None and reflect != bank["mission"]:
                problems.append(f"bank {bank_id!r}: mission and template bank.reflect_mission differ; give one")
            for key, needs, ident in (("mental_models", "mental model needs an", "id"),
                                      ("directives", "directive needs a", "name")):
                items = template.get(key) or []  # the schema allows null
                if not isinstance(items, list):
                    problems.append(f"bank {bank_id!r}: template {key} must be a list")
                elif not all(isinstance(i, dict) and isinstance(i.get(ident), str) and i[ident] for i in items):
                    problems.append(f"bank {bank_id!r}: every {needs} {ident}")
    webhooks = bank.get("webhooks", [])
    if not isinstance(webhooks, list):
        problems.append(f"bank {bank_id!r}: webhooks must be a list")
        webhooks = []
    urls = set()
    for hook in webhooks:
        if not isinstance(hook, dict) or not isinstance(hook.get("url"), str) or not hook["url"]:
            problems.append(f"bank {bank_id!r}: every webhook needs a url")
            continue
        where = f"bank {bank_id!r}: webhook {shown_url(hook['url'])}"
        if hook["url"] in urls:
            problems.append(f"{where}: listed twice (webhooks are matched by URL)")
        urls.add(hook["url"])
        problems += [f"{where}: unknown key {k!r} (allowed: {', '.join(WEBHOOK_KEYS)})"
                     for k in hook if k not in WEBHOOK_KEYS]
        problems += [f"{where}: {p}" for p in _url_problems(hook["url"])]
        if "event_types" in hook:
            if not (isinstance(hook["event_types"], list) and all(isinstance(e, str) for e in hook["event_types"])):
                problems.append(f"{where}: event_types must be a list of text")
            else:
                problems += [f"{where}: unknown event type {e!r} (allowed: {', '.join(WEBHOOK_EVENT_TYPES)})"
                             for e in hook["event_types"] if e not in WEBHOOK_EVENT_TYPES]
        if "enabled" in hook and not isinstance(hook["enabled"], bool):
            problems.append(f"{where}: enabled must be true or false")
        config = hook.get("http_config", {})
        if not isinstance(config, dict) or set(config) - set(WEBHOOK_HTTP_DEFAULTS):
            problems.append(f"{where}: http_config takes only {', '.join(WEBHOOK_HTTP_DEFAULTS)}")
        else:
            problems += [f"{where}: {p}" for p in _http_config_problems(config)]
        values = [v for k in ("headers", "params") if isinstance(config, dict) and isinstance(config.get(k), dict)
                  for v in config[k].values()]
        masked = REDACTED[:-1] in hook["url"] or REDACTED in values
        if masked:
            problems.append(f"{where}: carries a masked value from a printed `synedara bank export`; give the real "
                            "value, or capture the bank with `synedara bank export --out FILE`, which keeps it")
        if "secret_key" in hook and not (isinstance(hook["secret_key"], str)
                                         and WEBHOOK_SECRET_NAME.match(hook["secret_key"])):
            problems.append(f"{where}: secret_key must name a {WEBHOOK_SECRET_PREFIX}* secret")
    return problems


def _http_config_problems(config):
    """WebhookHttpConfig (webhooks/models.py:90-96) types method as text and the timeout as a number; delivery
    sends every method other than GET as POST (engine/memory_engine.py:5458-5461). Synedara refuses what
    would silently become POST, and a timeout that is not a positive whole number."""
    problems = []
    if "method" in config and not (isinstance(config["method"], str) and config["method"].upper() in WEBHOOK_METHODS):
        problems.append("http_config method must be GET or POST")
    timeout = config.get("timeout_seconds", 30)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout != int(timeout) or timeout <= 0:
        problems.append("http_config timeout_seconds must be a positive whole number")
    for key in ("headers", "params"):
        value = config.get(key, {})
        if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
            problems.append(f"http_config {key} values must be text")
    return problems


def _blocked(ip):
    # webhooks/url_guard.py:99-114: private, loopback, link-local, reserved, multicast, unspecified, CGNAT
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (ip in ipaddress.ip_network("100.64.0.0/10") if ip.version == 4 else False) or ip.is_private \
        or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified


def webhook_destination_problems(bank, allowed_hosts):
    """Upstream refuses, at webhook creation only, a host given as an address in a private range unless the
    engine setting HINDSIGHT_API_WEBHOOK_ALLOWED_HOSTS lists it (webhooks/url_guard.py:71-88, 117-136). The
    ranges come from this Python's ipaddress, which can differ from the engine's for rare reserved ranges."""
    hostnames, networks = set(), []
    for entry in (e.strip() for e in (allowed_hosts or "").split(",")):
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            hostnames.add(entry.lower())
    problems = []
    for hook in bank.get("webhooks") or []:
        host = urllib.parse.urlsplit(hook["url"]).hostname or ""
        if host in hostnames:
            continue
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            try:
                ip = ipaddress.IPv4Address(socket.inet_aton(host))
            except OSError:
                continue  # a DNS name: upstream checks it at delivery
        if _blocked(ip) and not any(ip in net for net in networks):
            problems.append(f"bank {bank['id']!r}: webhook {shown_url(hook['url'])}: host {host!r} is a "
                            "private/loopback/link-local address, which the engine refuses unless the engine setting "
                            f"{ALLOWED_HOSTS_SETTING} lists it (--engine-setting or --engine-env)")
    return problems


def desired_manifest(bank):
    """The manifest the file asks for, or None when it asks for nothing beyond the bank's existence."""
    manifest = json.loads(json.dumps(bank.get("template") or {}))
    if bank.get("mission"):
        manifest["bank"] = {**(manifest.get("bank") or {}), "reflect_mission": bank["mission"]}
    if not manifest:
        return None
    manifest.setdefault("version", MANIFEST_VERSION)
    return manifest


# --- upstream's JSON Schema --------------------------------------------------------------

def _resolve(schema, root):
    while "$ref" in schema:
        schema = root["$defs"][schema["$ref"].rsplit("/", 1)[-1]]
    return schema


def _branches(schema, root):
    schema = _resolve(schema, root)
    if "anyOf" in schema:
        return [b for option in schema["anyOf"] for b in _branches(option, root)]
    return [schema]


def unknown_keys(value, schema, root=None, where="template"):
    """Keys upstream's schema does not name. Upstream ignores them silently (pydantic's default),
    so a misspelt setting would never apply; Synedara refuses them instead."""
    root = root or schema
    problems = []
    branches = _branches(schema, root)
    if isinstance(value, dict):
        objects = [b for b in branches if "properties" in b]
        if not objects or any(b.get("additionalProperties") not in (None, False) for b in objects):
            return problems
        known = {k: b["properties"][k] for b in objects for k in b["properties"]}
        for key, item in value.items():
            if key not in known:
                problems.append(f"{where}: unknown key {key!r}")
            else:
                problems += unknown_keys(item, known[key], root, f"{where}.{key}")
    elif isinstance(value, list):
        for b in branches:
            if "items" in b:
                for i, item in enumerate(value):
                    problems += unknown_keys(item, b["items"], root, f"{where}[{i}]")
                break
    return problems


def with_defaults(value, schema, root):
    """A manifest item with upstream's defaults filled in (an import writes the item as a whole)."""
    obj = next((b for b in _branches(schema, root) if "properties" in b), None)
    if not isinstance(value, dict) or obj is None:
        return value
    result = {}
    for key, prop in obj["properties"].items():
        if key in value:
            result[key] = with_defaults(value[key], prop, root)
        elif "default" in prop:
            result[key] = with_defaults(json.loads(json.dumps(prop["default"])), prop, root)
    return {**value, **result}


# --- differences -------------------------------------------------------------------------

def _fmt(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _same_tags(wanted, live):
    # An empty manifest tag list leaves the stored tags alone (api/http.py:4547-4575).
    return not wanted or sorted(wanted) == sorted(live or [])


def _masked(config):
    return {**config, **{k: {n: REDACTED for n in config.get(k) or {}} for k in ("headers", "params")}}


class BankPlan:
    """What applying one entry would change on the live bank."""

    def __init__(self, bank_id):
        self.bank_id = bank_id
        self.exists = True
        self.lines = []           # human-readable differences, one per line, stable for --accept-diff
        self.config = {}          # bank config keys to import
        self.mental_models = []   # manifest items to import
        self.directives = []
        self.webhooks_create = []
        self.webhooks_update = []  # (webhook id, fields)
        self.unmanaged = []       # live items the file does not mention (left alone)
        self.removals = []        # with prune: ("mental_model" | "directive" | "webhook", id/name/url) to delete
        self.reset_config = False  # with prune: settings the file does not name are reset (then the file's re-set)
        self.name = None          # the display name to set, when it differs

    @property
    def changes(self):
        return bool(self.config or self.mental_models or self.directives or self.webhooks_create
                    or self.webhooks_update or self.removals or self.reset_config or self.name is not None)

    def manifest(self):
        manifest = {"version": MANIFEST_VERSION}
        if self.config:
            manifest["bank"] = self.config
        if self.mental_models:
            manifest["mental_models"] = self.mental_models
        if self.directives:
            manifest["directives"] = self.directives
        return manifest

    def add(self, text):
        self.lines.append(f"bank {self.bank_id}: {text}")


def canonical_config(config):
    """Per-bank settings with each renamed key under its new name; the new name's value wins (as upstream)."""
    result = {}
    for key, value in config.items():
        new = RENAMED_CONFIG.get(key)
        if new is None:
            result[key] = value
        elif new not in config or config[new] is None:
            result[new] = value
    return result


def plan(bank, live, live_webhooks, schema, prune=False, live_name=None):
    """Compare one entry with the live bank (`live` is its export, None when the bank does not exist; `live_name`
    its display name). With `prune` (configure --remove-unlisted-items), live settings, mental models, directives
    and webhooks the file does not name are removed instead of left alone: §6.1's rule holds unless the operator
    names the bank. A name the file does not give is always left alone: it is no setting with a default."""
    result = BankPlan(bank["id"])
    result.exists = live is not None
    if live is None:
        result.add("does not exist yet (created)")
        live, live_name = {}, None
    if "name" in bank and bank["name"] != live_name:
        result.name = bank["name"]
        result.add(f"name: file {_fmt(bank['name'])}, live {_fmt(live_name)}")
    elif "name" not in bank and result.exists and live_name not in (None, bank["id"]):
        result.unmanaged.append(f"bank {bank['id']}: name not in the banks file (left as is): {_fmt(live_name)}")
    wanted = desired_manifest(bank) or {}
    root = schema
    defs = schema.get("$defs", {})

    live_config = canonical_config(live.get("bank") or {})
    wanted_config = canonical_config(wanted.get("bank") or {})
    for key, value in wanted_config.items():
        if live_config.get(key) != value:
            result.config[key] = value
            result.add(f"bank.{key}: file {_fmt(value)}, live {_fmt(live_config.get(key))}")
    extra = sorted(set(live_config) - set(wanted_config))
    if extra and result.exists and prune:
        # The engine resets a bank's overrides only all at once; every setting the file names is imported again.
        result.reset_config = True
        result.config = dict(wanted_config)
        for key in extra:
            result.add(f"bank.{key}: removed (not in the banks file; the engine's default applies)")
    elif extra and result.exists:
        result.unmanaged.append(f"bank {bank['id']}: config not in the banks file (left as is): {', '.join(extra)}")

    live_models = {m["id"]: m for m in live.get("mental_models") or []}
    for item in wanted.get("mental_models") or []:
        full = with_defaults(item, defs.get("BankTemplateMentalModel", {}), root)
        current = live_models.get(full["id"])
        if current is None:
            result.mental_models.append(full)
            result.add(f"mental_model {full['id']}: missing live (created)")
            continue
        changed = [f for f in ("name", "source_query", "max_tokens", "trigger") if current.get(f) != full.get(f)]
        if not _same_tags(full.get("tags"), current.get("tags")):
            changed.append("tags")
        if changed:
            result.mental_models.append(full)
            for f in changed:
                result.add(f"mental_model {full['id']}: {f}: file {_fmt(full.get(f))}, live {_fmt(current.get(f))}")
    extra = sorted(set(live_models) - {m.get("id") for m in wanted.get("mental_models") or []})
    if extra and result.exists and prune:
        for model_id in extra:
            result.removals.append(("mental_model", model_id))
            result.add(f"mental_model {model_id}: removed (not in the banks file)")
    elif extra and result.exists:
        result.unmanaged.append(f"bank {bank['id']}: mental models not in the banks file (kept): {', '.join(extra)}")

    live_directives = {d["name"]: d for d in live.get("directives") or []}
    for item in wanted.get("directives") or []:
        full = with_defaults(item, defs.get("BankTemplateDirective", {}), root)
        current = live_directives.get(full["name"])
        if current is None:
            result.directives.append(full)
            result.add(f"directive {full['name']!r}: missing live (created)")
            continue
        changed = [f for f in ("content", "priority", "is_active") if current.get(f) != full.get(f)]
        if not _same_tags(full.get("tags"), current.get("tags")):
            changed.append("tags")
        if changed:
            result.directives.append(full)
            for f in changed:
                result.add(f"directive {full['name']!r}: {f}: file {_fmt(full.get(f))}, live {_fmt(current.get(f))}")
    extra = sorted(set(live_directives) - {d.get("name") for d in wanted.get("directives") or []})
    if extra and result.exists and prune:
        for name in extra:
            result.removals.append(("directive", name))
            result.add(f"directive {name!r}: removed (not in the banks file)")
    elif extra and result.exists:
        result.unmanaged.append(f"bank {bank['id']}: directives not in the banks file (kept): {', '.join(extra)}")

    by_url = {}
    for hook in live_webhooks:
        by_url.setdefault(hook["url"], []).append(hook)
    for hook in bank.get("webhooks") or []:
        current = by_url.get(hook["url"], [])
        if len(current) > 1:
            raise SynedaraError(f"bank {bank['id']}: {len(current)} webhooks with the URL {shown_url(hook['url'])}; "
                                "webhooks are matched by URL, so remove the duplicates in the admin UI first")
        if not current:
            result.webhooks_create.append(hook)
            result.add(f"webhook {shown_url(hook['url'])}: missing live (created)")
            continue
        fields = {}
        for key in ("event_types", "enabled"):
            if key in hook and (sorted(hook[key]) if key == "event_types" else hook[key]) != \
                    (sorted(current[0].get(key) or []) if key == "event_types" else current[0].get(key)):
                fields[key] = hook[key]
                result.add(f"webhook {shown_url(hook['url'])}: {key}: file {_fmt(hook[key])}, "
                           f"live {_fmt(current[0].get(key))}")
        if "http_config" in hook:
            config = {**WEBHOOK_HTTP_DEFAULTS, **hook["http_config"]}
            live_http = {**WEBHOOK_HTTP_DEFAULTS, **(current[0].get("http_config") or {})}
            if config != live_http:
                fields["http_config"] = config
                result.add(f"webhook {shown_url(hook['url'])}: http_config: file {_fmt(_masked(config))}, "
                           f"live {_fmt(_masked(live_http))}")
        if fields:
            result.webhooks_update.append((current[0]["id"], fields))
    extra = sorted(set(by_url) - {h["url"] for h in bank.get("webhooks") or []})
    if extra and result.exists and prune:
        for url in extra:
            result.removals.append(("webhook", url))
            result.add(f"webhook {shown_url(url)}: removed (not in the banks file)")
    elif extra and result.exists:
        result.unmanaged.append(f"bank {bank['id']}: webhooks not in the banks file (kept): "
                                + ", ".join(shown_url(url) for url in extra))
    return result


def live_state(api, bank_id):
    live = api.export_bank(bank_id)
    return live, (api.list_webhooks(bank_id) if live is not None else [])


def plan_live(api, bank, schema, prune=False):
    """`plan` against the live bank: its export, webhooks and display name."""
    live, hooks = live_state(api, bank["id"])
    return plan(bank, live, hooks, schema, prune=prune,
                live_name=api.bank_name(bank["id"]) if live is not None else None)


# --- validate, apply, drift, export ------------------------------------------------------

def validate_remote(api, banks, settings, secrets, engine_settings=None):
    """Every manifest against upstream's schema and a dry-run import, and every webhook destination against
    the engine's own rule, before anything is applied. `engine_settings` are the engine's pass-through
    settings it will run with (HINDSIGHT_API_WEBHOOK_ALLOWED_HOSTS)."""
    schema = api.bank_template_schema()
    problems = []
    allowed_hosts = (engine_settings or {}).get(ALLOWED_HOSTS_SETTING, "")
    for bank in banks:
        manifest = desired_manifest(bank)
        problems += webhook_destination_problems(bank, allowed_hosts)
        for hook in bank.get("webhooks") or []:
            if hook.get("secret_key") and not secrets.get(hook["secret_key"]):
                problems.append(f"bank {bank['id']!r}: webhook {shown_url(hook['url'])}: secret {hook['secret_key']} "
                                "is not in the runtime secrets (import it with --secrets-file)")
        if manifest is None:
            continue
        found = unknown_keys(manifest, schema)
        if found:
            problems += [f"bank {bank['id']!r}: {p}" for p in found]
            continue
        if manifest.get("mental_models") and settings.get("SYNEDARA_AI") != "on":
            # Upstream refuses mental-model work without an LLM (engine/memory_engine.py:24328-24338),
            # after a dry run has passed; refuse it here, before anything is written.
            problems.append(f"bank {bank['id']!r}: the template has mental models, which need ai=on")
            continue
        try:
            api.import_bank(bank["id"], manifest, dry_run=True)
        except SynedaraError as e:
            problems.append(f"bank {bank['id']!r}: {e}")
    if problems:
        raise SynedaraError("the banks file is not valid; nothing was applied:\n  - " + "\n  - ".join(problems))
    return schema


def apply(api, banks, secrets, schema, accept=False, prune=(), leave=False):
    """Create missing banks and apply what differs, after showing it; with `leave` (configure --leave-bank-diff),
    an existing bank's differences are left as they are. Returns the lines left so."""
    plans = [plan_live(api, bank, schema, prune=bank["id"] in prune) for bank in banks]
    for item in plans:
        for line in item.unmanaged:
            info(f"  {line}")
    overwrite = [line for item in plans if item.exists for line in item.lines]
    left = []
    if overwrite and leave:
        info("The banks file differs from the live banks; the differences are left as they are (`synedara check` "
             "reports them):\n  " + "\n  ".join(overwrite))
        plans = [item for item in plans if not (item.exists and item.lines)]
        left = overwrite
    elif overwrite:
        info("The banks file differs from the live banks:\n  " + "\n  ".join(overwrite))
        if not accept and not asked("Apply the banks file to the live banks?", "bank-diff"):
            raise SynedaraError("bank differences not applied: confirm them to apply the banks file, or align the "
                                "banks file with the live banks on the Banks page" if from_console() else
                                "bank differences not applied (re-run with --accept-bank-diff, or align the banks "
                                "file, e.g. with `synedara bank export`); `synedara check` reports them", code=2)
    by_id = {b["id"]: b for b in banks}
    for item in plans:
        if item.reset_config:
            api.reset_bank_config(item.bank_id)
            record_change(f"bank {item.bank_id}: settings not in the banks file reset")
        if not item.exists or item.config or item.mental_models or item.directives:
            api.import_bank(item.bank_id, item.manifest())
        if item.name is not None:  # after the import, which creates a missing bank
            api.set_bank_name(item.bank_id, item.name)
        for hook in item.webhooks_create:
            api.create_webhook(item.bank_id, webhook_body(hook, secrets))
        for webhook_id, fields in item.webhooks_update:
            api.update_webhook(item.bank_id, webhook_id, fields)
        remove_items(api, item)
        outcome = "created" if not item.exists else ("updated" if item.changes else "unchanged")
        info(f"  bank {item.bank_id}: {outcome}")
        if outcome != "unchanged":
            record_change(f"bank {item.bank_id}: {outcome}")
        if item.changes or not item.exists:
            after = plan_live(api, by_id[item.bank_id], schema)
            for line in after.lines:
                warn(f"{line} — still differs after the import; the engine stores this value in another form. "
                     "Capture it with `synedara bank export` and use that form in the banks file")
    return left


def rotate_webhook_secrets(api, banks, secrets, keys):
    """A changed SYNEDARA_WEBHOOK_SECRET_* reaches every live webhook of the banks file that names it. The
    engine never returns a secret, so the stored value is the only record of what it holds; PATCH sets it
    in place (api/http.py:10215-10217 at v1.1.0)."""
    for key in keys:
        count = 0
        for bank in banks:
            hooks = [h for h in bank.get("webhooks") or [] if h.get("secret_key") == key]
            if not hooks:
                continue
            live = {h["url"]: h["id"] for h in api.list_webhooks(bank["id"])}
            for hook in hooks:
                if hook["url"] in live:
                    api.update_webhook(bank["id"], live[hook["url"]], {"secret": secrets[key]})
                    count += 1
        info(f"  webhook signing secret {key} rotated on {count} webhook(s)")
        record_change(f"webhook signing secret {key} rotated")


def remove_items(api, item):
    """A plan's removals, deleted live (configure --remove-unlisted-items)."""
    if not item.removals:
        return
    directives = {d["name"]: d["id"] for d in api.list_directives(item.bank_id)}
    hooks = {h["url"]: h["id"] for h in api.list_webhooks(item.bank_id)}
    for kind, name in item.removals:
        if kind == "mental_model":
            api.delete_mental_model(item.bank_id, name)
        elif kind == "directive":
            api.delete_directive(item.bank_id, directives[name])
        else:
            api.delete_webhook(item.bank_id, hooks[name])
        record_change(f"bank {item.bank_id}: {kind} {shown_url(name) if kind == 'webhook' else name} removed")


def webhook_body(hook, secrets):
    body = {k: v for k, v in hook.items() if k in ("url", "event_types", "enabled")}
    if "http_config" in hook:
        body["http_config"] = {**WEBHOOK_HTTP_DEFAULTS, **hook["http_config"]}
    if hook.get("secret_key"):
        body["secret"] = secrets[hook["secret_key"]]
    return body


def drift(api, banks):
    """(differences, unmanaged) between the banks file and the live banks, for `check`."""
    schema = api.bank_template_schema()
    lines, unmanaged = [], []
    for bank in banks:
        item = plan_live(api, bank, schema)
        lines += item.lines
        unmanaged += item.unmanaged
    return lines, unmanaged


def export_entry(api, bank_id, redact=True):
    """A live bank as a banks entry: its name (when it is not the id), manifest and webhooks (secrets are never
    returned). `redact` masks webhook URLs, header and parameter values; such an entry is refused as a banks
    file."""
    manifest = api.export_bank(bank_id)
    if manifest is None:
        raise SynedaraError(f"bank {bank_id!r} does not exist")
    manifest = {k: v for k, v in manifest.items() if v is not None}
    name = api.bank_name(bank_id)
    entry = {"id": bank_id, **({"name": name} if name not in (None, bank_id) else {}), "template": manifest}
    hooks = []
    for hook in api.list_webhooks(bank_id):
        config = hook.get("http_config") or {}
        hooks.append({"url": shown_url(hook["url"]) if redact else hook["url"],
                      "event_types": hook.get("event_types", []),
                      "enabled": hook.get("enabled", True),
                      "http_config": _masked(config) if redact else config})
    if hooks:
        entry["webhooks"] = hooks
    return entry
