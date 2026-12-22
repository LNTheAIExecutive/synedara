"""Every LLM of the AI forms as one entry (guide 7.3, 7.4, 7.13): the provider catalogue, the entries an LLM settings
file holds, their form fields, and the one validation the AI page, the setup wizard and the terminal setup share.

An entry is the primary LLM (id ""), a failover member of the default chain ("default-1"), a per-operation LLM
("retain") or one of its members ("retain-1"), or the vision LLM ("vision"). Upstream reads them as
HINDSIGHT_API_[<OP>_]LLM_[<n>_]{PROVIDER,MODEL,API_KEY,BASE_URL} and HINDSIGHT_API_VLM_* (config.py:170-172,
482-560, 491-494, 3149-3203 at v1.3.0). A per-operation LLM takes every unset value from the default LLM, the
vision LLM from the retain LLM (engine/memory_engine.py:3240-3347). A Codex login is read for the primary and for
members only (config.py:909, 3193).
"""
import ipaddress
import json
import threading
import time
from html import escape
from urllib.parse import urlsplit

from synedara_cli import llm, models
from synedara_cli.util import SynedaraError, write_text_atomic
from . import auth, pages

GROUPS = (("key", "API key", "a provider's API, paid per use: needs the API key from the provider's dashboard"),
          ("login", "Subscription login", "a chat subscription you already pay for, signed in with its own login"),
          ("router", "Router", "one account and key that reach the models of many providers"),
          ("local", "Model on your own machine", "a model server you run, such as Ollama or LM Studio: needs "
                                                 "its address as the engine reaches it"),
          ("cloud", "Cloud account", "a model in your Google Cloud or AWS account"),
          ("other", "Other", "offered by this engine release; Synedara has no description of it yet"))
GROUP_NAMES = {g: label for g, label, _ in GROUPS}

# provider -> (group, one line, needs). needs: "key" an API key, "key?" an optional key, "base" a base URL,
# "base?" an optional base URL (a proxy or another endpoint of the same API), "codex" a Codex login (auth.json),
# "token" a `claude setup-token` token.
CATALOG = {
    "openai": ("key", "OpenAI API", ("key", "base?")),
    "openai-responses": ("key", "OpenAI API through its Responses endpoint (the same key as openai)", ("key", "base?")),
    "anthropic": ("key", "Anthropic API (Claude models)", ("key", "base?")),
    "gemini": ("key", "Google Gemini API (an AI Studio key)", ("key",)),
    "groq": ("key", "Groq API", ("key", "base?")),
    "deepseek": ("key", "DeepSeek API", ("key", "base?")),
    "minimax": ("key", "MiniMax API", ("key", "base?")),
    "meta": ("key", "Meta Llama API", ("key", "base?")),
    "zai": ("key", "Z.ai API (GLM models)", ("key", "base?")),
    "fireworks": ("key", "Fireworks AI API", ("key", "base?")),
    "volcano": ("key", "Volcano Engine API (Doubao models); needs its base URL too", ("key", "base")),
    "ollama-cloud": ("key", "Ollama's hosted models (ollama.com)", ("key", "base?")),
    "openrouter": ("router", "OpenRouter", ("key", "base?")),
    "requesty": ("router", "Requesty", ("key", "base?")),
    "atlas": ("router", "Atlas Cloud", ("key", "base?")),
    "opencode-go": ("router", "OpenCode Go", ("key", "base?")),
    "litellm": ("router", "LiteLLM: a LiteLLM proxy's address and key, or a model named with its provider prefix",
                ("key?", "base?")),
    "ollama": ("local", "Ollama", ("base",)),
    "lmstudio": ("local", "LM Studio's server", ("base",)),
    "openai-codex": ("login", "ChatGPT subscription through a Codex login (the auth.json `codex login` writes)",
                     ("codex", "base?")),
    "claude-code": ("login", "Claude Pro or Max subscription through a token from `claude setup-token`", ("token",)),
}
NOT_OFFERED = {
    "chatgpt": ("login", "it signs in with its own login store (`hindsight-admin chatgpt login`), which the engine "
                         "container does not get"),
    "cursor": ("login", "it needs the Cursor agent program, which the engine image does not have"),
    "github-copilot": ("login", "it signs in with the Copilot program's login or a GitHub token in its own "
                                "environment variable, neither of which the engine container gets"),
    "nous": ("login", "it reads its own login file (~/.hermes/auth.json), which the engine container does not get"),
    "xai-oauth": ("login", "it signs in with a device code into its own token store, which the engine container "
                           "does not get"),
    "antigravity": ("login", "it needs Google's Antigravity program (agy) and its own login, which the engine image "
                             "does not have"),
    "vertexai": ("cloud", "it needs a Google Cloud project and a service-account key file inside the engine "
                          "container"),
    "bedrock": ("cloud", "it needs AWS credentials in the engine container's environment"),
    "llamacpp": ("local", "it runs a GGUF model file inside the engine container"),
    "litellmrouter": ("router", "it needs a LiteLLM router configuration (JSON) instead of a model"),
    "mock": ("other", "it is a test double"),
    "none": ("other", "it means no LLM: choose AI off instead"),
}

SLOTS = (("default", "HINDSIGHT_API_LLM_", "", "Default"),
         ("retain", "HINDSIGHT_API_RETAIN_LLM_", "RETAIN", "Retain (facts from what agents store)"),
         ("reflect", "HINDSIGHT_API_REFLECT_LLM_", "REFLECT", "Reflect (answers from memory)"),
         ("consolidation", "HINDSIGHT_API_CONSOLIDATION_LLM_", "CONSOLIDATION", "Consolidation"),
         ("mental_model_refresh", "HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_", "MENTAL_MODEL_REFRESH",
          "Knowledge-page refresh"),
         ("vision", "HINDSIGHT_API_VLM_", None, "Vision (images in documents)"))
SLOT = {name: (prefix, op, label) for name, prefix, op, label in SLOTS}
OWNED = ("PROVIDER", "MODEL", "API_KEY", "BASE_URL")
FIELDS = ("provider", "model", "api_key", "base_url", "codex_auth")
DRAFT_SECONDS = 60 * 60


# --- entries ---------------------------------------------------------------------------------------

def parse_id(entry_id):
    """"" -> ("default", 0); "default-2" -> ("default", 2); "retain" -> ("retain", 0)."""
    if not entry_id:
        return "default", 0
    slot, _, n = entry_id.partition("-")
    if slot not in SLOT or (n and not (n.isdigit() and int(n) > 0 and SLOT[slot][1] is not None)) \
            or (slot == "default" and not n):
        raise SynedaraError(f"{entry_id!r} is not an LLM of this form")
    return slot, int(n or 0)


def make_id(slot, n=0):
    if slot == "default":
        return f"default-{n}" if n else ""
    return f"{slot}-{n}" if n else slot


def prefix(entry_id):
    slot, n = parse_id(entry_id)
    return SLOT[slot][0] + (f"{n}_" if n else "")


def codex_key(entry_id):
    """The Codex login key (llm.parse_login) of an entry, or None where upstream reads no login."""
    slot, n = parse_id(entry_id)
    if slot == "default":
        return str(n) if n else ""
    op = SLOT[slot][1]
    return f"{op}_{n}" if op and n else None


def label(entry_id):
    slot, n = parse_id(entry_id)
    if not entry_id:
        return "Primary LLM"
    name = SLOT[slot][2]
    return f"{name}: failover member {n}" if n else name


def name(entry_id, field):
    return field if not entry_id else f"{entry_id}-{field}"


def owned(key):
    """Is this LLM setting one an entry's fields hold (or a Codex login Synedara writes itself)?"""
    for slot, (base, op, _) in SLOT.items():
        if not key.startswith(base):
            continue
        rest = key[len(base):]
        head, _, tail = rest.partition("_")
        if head.isdigit() and op is not None:
            rest = tail
        if rest in OWNED or rest == "CODEX_HOME":
            return True
    return False


def order(ids):
    slots = [s for s, *_ in SLOTS]
    return sorted(set(ids), key=lambda i: (slots.index(parse_id(i)[0]), parse_id(i)[1]))


def ids_in(env):
    """The entries an LLM settings file holds (the primary always), as upstream reads them: members stop at the
    first gap (config.py:2804-2849)."""
    found = [""]
    for slot, (base, op, _) in SLOT.items():
        if slot != "default" and any(env.get(base + f) for f in OWNED):
            found.append(slot)
        if op is None:
            continue
        n = 1
        while env.get(f"{base}{n}_PROVIDER"):
            found.append(make_id(slot, n))
            n += 1
    return order(found)


def from_env(env, primary_provider):
    """[{id, provider, model, base_url}] of every entry (no credentials)."""
    rows = []
    for entry_id in ids_in(env):
        base = prefix(entry_id)
        rows.append({"id": entry_id, "provider": primary_provider if not entry_id else env.get(base + "PROVIDER", ""),
                     "model": env.get(base + "MODEL", ""), "base_url": env.get(base + "BASE_URL", "")})
    return rows


def form_from_env(env, primary_provider):
    """Form fields for the entries an LLM settings file holds, credentials as typed values (the terminal setup's
    file of KEY=VALUE lines), and the rest of the file as further settings."""
    form = {"entries": ",".join(i for i in ids_in(env) if i)}
    for row in from_env(env, primary_provider):
        for field in ("provider", "model", "base_url"):
            if row["id"] or field != "provider":
                form[name(row["id"], field)] = row[field]
        form[name(row["id"], "api_key")] = env.get(prefix(row["id"]) + "API_KEY", "")
    rest = {k: v for k, v in env.items() if not owned(k)}
    return form, rest


def form_ids(form):
    """The entries a posted form holds: the primary, and those its hidden `entries` field lists."""
    listed = [i.strip() for i in form.get("entries", "").split(",") if i.strip()]
    for entry_id in listed:
        parse_id(entry_id)
    return order([""] + listed)


def addable(ids):
    """[(id, label)] of the entries that can be added: the next member of each chain, a missing per-operation or
    vision LLM."""
    present = set(ids)
    options = []
    for slot, (base, op, _) in SLOT.items():
        if slot != "default" and slot not in present:
            options.append((slot, label(slot)))
        if op is not None:
            n = 1
            while make_id(slot, n) in present:
                n += 1
            options.append((make_id(slot, n), label(make_id(slot, n))))
    return options


def removable(entry_id, ids):
    """Only the last member of a chain can go (the chain stays numbered without gaps, no Codex login moves)."""
    if not entry_id:
        return False
    slot, n = parse_id(entry_id)
    return not n or make_id(slot, n + 1) not in ids


# --- the catalogue ---------------------------------------------------------------------------------

def catalog(rows):
    """{group: [(provider, one line, needs, default model)]} of the engine's providers the Console can set up,
    and [(provider, group, reason)] of those it cannot."""
    offered, refused = {}, []
    for row in sorted(rows or [], key=lambda r: r["name"]):
        provider = row["name"]
        if provider in NOT_OFFERED:
            refused.append((provider,) + NOT_OFFERED[provider])
            continue
        group, line, needs = CATALOG.get(provider) or ("other", "", generic_needs(row))
        offered.setdefault(group, []).append((provider, line, needs, row.get("default_model") or ""))
    return offered, refused


def generic_needs(row):
    """What a provider Synedara has no description of needs: a key when the engine says so, a base URL maybe."""
    return ("key", "base?") if row and row.get("requires_key") else ("key?", "base?")


def needs_of(provider, rows):
    if provider in CATALOG:
        return CATALOG[provider][2]
    return generic_needs(next((r for r in rows or [] if r["name"] == provider), None))


def provider_select(entry_id, value, rows, error=None, inherit=None):
    """The grouped provider choice: an <optgroup> per group, each option with its one line and what it needs
    (data-needs, read by console.js to show only the fields that provider uses)."""
    field = name(entry_id, "provider")
    offered, _ = catalog(rows)
    options = '<option value="">choose</option>' if inherit is None else \
        f'<option value=""{" selected" if not value else ""}>{escape(inherit)}</option>'
    known = {p for group in offered.values() for p, *_ in group}
    if value and value not in known:
        why = "load the provider list" if rows is None else "kept as set; not offered for a new choice"
        options += f'<option value="{escape(value)}" selected>{escape(value)} ({why})</option>'
    for group, group_label, line in GROUPS:
        if group not in offered:
            continue
        items = "".join(
            f'<option value="{escape(p)}" data-needs="{" ".join(needs + (("list",) if models.listing(p) else ()))}"'
            f'{" selected" if p == value else ""}>{escape(p)}{" — " + escape(text) if text else ""}</option>'
            for p, text, needs, _ in offered[group])
        options += f'<optgroup label="{escape(group_label)}: {escape(line)}">{items}</optgroup>'
    hint = "Grouped by what each needs; the list comes from the engine."
    attrs = f' aria-describedby="{field}-hint{" " + field + "-error" if error else ""}"' + \
        (' aria-invalid="true"' if error else "")
    return (f'<div class="field"><label for="{field}">Provider</label><p class="hint" id="{field}-hint">'
            f'{escape(hint)}</p>' + (f'<p class="error" id="{field}-error">{escape(error)}</p>' if error else "")
            + f'<select id="{field}" name="{field}" data-provider{attrs}>{options}</select></div>')


def not_offered_note(rows):
    _, refused = catalog(rows)
    if not refused:
        return ""
    items = "".join(f"<li><strong>{escape(p)}</strong> ({escape(GROUP_NAMES.get(g, g))}): {escape(why)}</li>"
                    for p, g, why in refused)
    groups = "".join(f"<li><strong>{escape(label_)}</strong>: {escape(line)}</li>" for g, label_, line in GROUPS
                     if g != "cloud")
    return (f'<details class="providers"><summary>About the provider groups, and the providers not offered'
            f'</summary><ul>{groups}</ul><p>Not offered, because the Console cannot set up their sign-in:</p>'
            f"<ul>{items}</ul></details>")


# --- the draft: typed credentials and fetched model lists, kept on the server only --------------------

class Draft:
    """<runtime>/console/<filename> (0600): credentials typed into the form, each with the provider it was typed
    for, and the model lists fetched per entry. Never sent back to the browser; deleted on apply and cancel, and
    ignored DRAFT_SECONDS after its last change (then deleted by sweep). Without an install (the terminal setup) it
    lives in memory."""
    _lock = threading.Lock()

    def __init__(self, install=None, filename=None):
        self.install = install
        self.path = install.runtime / "console" / filename if install is not None else None
        self._memory = {"keys": {}, "models": {}}

    def read(self):
        if self.path is None:
            return self._memory
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {"keys": {}, "models": {}}
        except (OSError, ValueError) as e:
            raise SynedaraError(f"cannot read {self.path}: {e}")
        if time.time() - data.get("changed", 0) > DRAFT_SECONDS:
            return {"keys": {}, "models": {}}  # removed by the next change, clear() or sweep()
        return data

    def _update(self, change):
        if self.path is None:
            change(self._memory)
            return
        auth.folder(self.install)
        with self._lock:
            data = self.read()
            data["changed"] = time.time()
            change(data)
            write_text_atomic(self.path, json.dumps(data) + "\n", 0o600)

    def keep(self, entry_id, provider, typed):
        """Typed credentials of one entry ({api_key, codex_auth}, empty ones ignored)."""
        typed = {k: v for k, v in typed.items() if v}
        if typed:
            self._update(lambda d: d["keys"].__setitem__(entry_id or "primary", {"provider": provider, **typed}))

    def secret(self, entry_id, provider, field):
        kept = self.read()["keys"].get(entry_id or "primary") or {}
        return kept.get(field) if kept.get("provider") == provider else None

    def save_models(self, entry_id, provider, base_url, listed):
        self._update(lambda d: d["models"].__setitem__(entry_id or "primary", {
            "provider": provider, "base_url": base_url, "models": listed,
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))

    def models(self, entry_id, provider, base_url):
        kept = self.read()["models"].get(entry_id or "primary") or {}
        return kept if (kept.get("provider"), kept.get("base_url")) == (provider, base_url) else None

    def drop(self, entry_id):
        if self.path is None or self.path.exists():
            self._update(lambda d: (d["keys"].pop(entry_id or "primary", None),
                                    d["models"].pop(entry_id or "primary", None)))

    def clear(self):
        if self.path is None:
            self._memory = {"keys": {}, "models": {}}
        else:
            with self._lock:
                self.path.unlink(missing_ok=True)

    def sweep(self):
        """An abandoned draft (no apply or cancel) is deleted once it has expired."""
        if self.path is not None and self.path.exists():
            with self._lock:
                try:
                    changed = json.loads(self.path.read_text()).get("changed", 0)
                except (OSError, ValueError):
                    changed = 0
                if time.time() - changed > DRAFT_SECONDS:
                    self.path.unlink(missing_ok=True)


# --- one validation --------------------------------------------------------------------------------

def loopback(host):
    """Inside the engine's container a loopback address is the container itself."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost" or host.lower().endswith(".localhost")


def check_base_url(value):
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment \
            or parts.username or parts.password:  # not echoed: a query or a login may carry a credential
        raise SynedaraError("expected http(s)://host[:port][/path], without a query or a login in it")
    if loopback(parts.hostname):
        raise SynedaraError(f"{parts.hostname} is the engine's own container, not this server: enter the address "
                            "of the machine the model server runs on, as the engine reaches it")


def values_of(form, entry_id):
    return {f: (form.get(name(entry_id, f), "") if f in ("api_key", "codex_auth") else
                form.get(name(entry_id, f), "").strip()) for f in FIELDS} | \
        {"provider": form.get(name(entry_id, "provider"), "").strip().lower()}


# The address the default LLM has without a base URL of its own, which a per-operation LLM inherits
# (config.get_llm_base_url, config.py:6469-6483; memory_engine.py:3088 at v1.3.0). ollama and lmstudio need their own.
INHERITED_BASE = {"groq": "https://api.groq.com/openai/v1", "ollama-cloud": "https://ollama.com/v1"}


def inherits(entry_id):
    """A per-operation or vision LLM: every value it does not set comes from another LLM."""
    slot, n = parse_id(entry_id)
    return slot != "default" and not n


class Context:
    """What one validation needs besides the form: the engine's providers (None until loaded), the stored LLM
    settings and primary provider, the Codex logins that exist, the draft, and which entries are new."""

    def __init__(self, rows, stored_env, stored_primary, logins, draft, new=()):
        self.rows, self.stored, self.stored_primary = rows, stored_env, stored_primary
        self.logins, self.draft, self.new = set(logins), draft, set(new)

    def stored_provider(self, entry_id):
        return self.stored_primary if not entry_id else self.stored.get(prefix(entry_id) + "PROVIDER", "")

    def stored_effective(self, entry_id):
        """The provider the stored entry talked to, its own or the one it inherited."""
        own = self.stored_provider(entry_id)
        if own or not inherits(entry_id):
            return own
        if parse_id(entry_id)[0] == "vision":
            return self.stored.get("HINDSIGHT_API_RETAIN_LLM_PROVIDER") or self.stored_primary
        return self.stored_primary

    def stored_value(self, entry_id, effective, key):
        """A stored credential or base URL belongs to the provider it was saved for."""
        if entry_id in self.new or self.stored_effective(entry_id) != effective:
            return None
        return self.stored.get(prefix(entry_id) + key) or None


def parent_provider(entry_id, form):
    """The provider an empty per-operation (or vision) provider takes: the default LLM's; the vision LLM takes the
    retain LLM's, itself perhaps the default's (memory_engine.py:3064, 3112)."""
    slot, n = parse_id(entry_id)
    if slot == "vision" and "retain" in form_ids(form):
        own = form.get(name("retain", "provider"), "").strip().lower()
        return own or form.get("provider", "").strip().lower()
    return form.get("provider", "").strip().lower()


def effective(entry_id, form):
    provider = values_of(form, entry_id)["provider"]
    return provider or (parent_provider(entry_id, form) if inherits(entry_id) else "")


def credential(entry_id, form, ctx):
    """The credential the check uses: typed, else the draft's, else the stored one, the last two only for the
    provider the entry talks to now."""
    now = effective(entry_id, form)
    return values_of(form, entry_id)["api_key"] or (ctx.draft.secret(entry_id, now, "api_key") if ctx.draft
                                                    else None) or ctx.stored_value(entry_id, now, "API_KEY")


def base_url(entry_id, form, ctx):
    """The base URL posted, or, when the field was not sent (hidden for this provider), the stored one for the
    same provider: a field not sent is unchanged."""
    field = name(entry_id, "base_url")
    if field in form:
        return form[field].strip()
    return ctx.stored_value(entry_id, effective(entry_id, form), "BASE_URL") or ""


def key_holder(entry_id, form, ctx):
    """The provider whose credential a per-operation or vision LLM without its own takes: the default LLM's; for
    the vision LLM the retain LLM's when that has its own credential (memory_engine.py:3065, 3115)."""
    default = form.get("provider", "").strip().lower()
    if parse_id(entry_id)[0] == "vision" and "retain" in form_ids(form):
        if credential("retain", form, ctx):
            return effective("retain", form) or default
    return default


def check(form, ctx):
    """(env, codex {login key: auth.json text}, errors {field: message}) of every entry in the form. A provider
    not offered for a new choice is kept as it is stored (an install set up on the command line)."""
    env, codex, errors = {}, {}, {}
    if ctx.rows is None:
        return env, codex, {"provider": "Load the engine's provider list first (the button on this page)."}
    offered, _ = catalog(ctx.rows)
    choices = {p: (needs, default) for group in offered.values() for p, _, needs, default in group}
    engine = {r["name"]: r for r in ctx.rows}
    for entry_id in form_ids(form):
        v = values_of(form, entry_id)

        def field(f, entry_id=entry_id):
            return name(entry_id, f)
        slot, n = parse_id(entry_id)
        provider, now = v["provider"], effective(entry_id, form)
        base = prefix(entry_id)
        if not provider and not inherits(entry_id):
            errors[field("provider")] = "Choose the provider"
            continue
        kept = provider in engine and entry_id not in ctx.new and provider == ctx.stored_provider(entry_id)
        if provider and provider not in choices and not kept:
            errors[field("provider")] = (f"{provider} is not offered here: " + NOT_OFFERED[provider][1]
                                         if provider in NOT_OFFERED else f"{provider} is not offered by the engine")
            continue
        if provider and entry_id:
            env[base + "PROVIDER"] = provider
        needs, default = choices.get(now) or (generic_needs(engine.get(now)), (engine.get(now) or {}).get(
            "default_model") or "")
        # own: this entry talks to another provider than the one whose credential and address it would inherit
        own = bool(provider) and not (inherits(entry_id) and provider == key_holder(entry_id, form, ctx))
        if v["model"]:
            env[base + "MODEL"] = v["model"]
            fetched = ctx.draft.models(entry_id, now, v["base_url"]) if ctx.draft and own else None
            ids = {m["id"] for m in (fetched or {}).get("models", [])}
            if fetched and v["model"] not in ids:
                near = models.closest(v["model"], fetched["models"])
                errors[field("model")] = (f"{v['model']} is not among the models {now} listed for this "
                                          f"credential" + (f"; closest: {', '.join(near)}" if near else "")
                                          + "; choose one, or fetch the list again")
        elif own:  # an LLM that inherits its provider takes the default's model too (memory_engine.py:3066)
            errors[field("model")] = "Enter the model" + (f" (the engine's default for {now} is {default})"
                                                          if default else "")
        address = base_url(entry_id, form, ctx)
        takes_base = bool({"base", "base?"} & set(needs))
        if address and own and not takes_base:
            errors[field("base_url")] = f"{now} takes no base URL: empty the field"
        elif address:
            try:
                check_base_url(address)
                env[base + "BASE_URL"] = address
            except SynedaraError as e:
                errors[field("base_url")] = str(e)
        elif "base" in needs and own:
            errors[field("base_url")] = (f"{now} needs its base URL: the address of its server as the engine "
                                         "reaches it (not localhost: that is the engine's own container)")
        elif own and inherits(entry_id) and slot != "vision" and takes_base:
            inherited = base_url("", form, ctx) or INHERITED_BASE.get(form.get("provider", "").strip().lower(), "")
            codex_ignores = provider == "openai-codex" and inherited.rstrip("/").endswith("/v1")  # codex_llm.py:363
            if inherited and not codex_ignores:
                errors[field("base_url")] = (f"Enter its base URL: without one it takes the default LLM's "
                                             f"({inherited}), which is not {provider}'s")
        key = credential(entry_id, form, ctx)
        if key:
            env[base + "API_KEY"] = key
        elif own and ("key" in needs or "token" in needs):
            errors[field("api_key")] = (f"{now} needs a token from `claude setup-token`" if "token" in needs
                                        else f"{now} needs a credential (an API key)")
        if "codex" in needs and provider:
            login = codex_key(entry_id)
            text = v["codex_auth"].strip() or (ctx.draft.secret(entry_id, provider, "codex_auth") or ""
                                               if ctx.draft else "")
            if login is None:
                if own:
                    errors[field("provider")] = ("openai-codex here would use the primary LLM's Codex login; the "
                                                 "engine reads its own login only for the primary and members")
            elif text:
                try:
                    llm.check_auth(text, "Codex login")
                    codex[login] = text
                except SynedaraError as e:
                    errors[field("codex_auth")] = str(e)
            elif login not in ctx.logins or entry_id in ctx.new:
                errors[field("codex_auth")] = "openai-codex needs a Codex login: paste its auth.json"
    return env, codex, errors


def with_strategy(env):
    """Guide §1: a chain with members needs the failover strategy, or upstream ignores the members."""
    env = dict(env)
    for slot, (base, op, _) in SLOT.items():
        if op is not None and f"{base}1_PROVIDER" in env:
            env.setdefault(f"{base}STRATEGY", '{"mode":"failover"}')
    return env


def fetch(form, entry_id, ctx):
    """Ask the entry's provider for its models with the credential the check would use; the list is kept in the
    draft for that provider and base URL. Raises SynedaraError with the operator's message."""
    v = values_of(form, entry_id)
    if not v["provider"]:
        raise SynedaraError("Choose the provider first")
    if models.listing(v["provider"]) is None:
        raise SynedaraError(f"{v['provider']} has no model list the Console can ask; type the model")
    if v["base_url"]:
        check_base_url(v["base_url"])  # as on saving: never a login or a query in it, never loopback
    key = credential(entry_id, form, ctx) or ""
    if "key" in needs_of(v["provider"], ctx.rows) and not key:
        raise SynedaraError(f"Enter the credential for {v['provider']} first")
    listed = models.fetch(v["provider"], key, v["base_url"])
    ctx.draft.save_models(entry_id, v["provider"], v["base_url"], listed)
    return listed


def keep_typed(form, ctx):
    """Every credential typed into the form, into the draft (before a re-render, which never shows them), under the
    provider the entry talks to."""
    for entry_id in form_ids(form):
        v = values_of(form, entry_id)
        ctx.draft.keep(entry_id, effective(entry_id, form), {"api_key": v["api_key"],
                                                             "codex_auth": v["codex_auth"].strip()})


# --- the form --------------------------------------------------------------------------------------

def model_field(entry_id, value, provider, rows, fetched, error):
    field = name(entry_id, "model")
    default = next((r.get("default_model") or "" for r in rows or [] if r["name"] == provider), "")
    if fetched:
        listed = fetched["models"]
        options = [(m["id"], m["id"] + (f" — {m['name']}" if m.get("name") and m["name"] != m["id"] else ""))
                   for m in listed]
        if value and value not in {m["id"] for m in listed}:
            options.insert(0, (value, f"{value} (not in the fetched list)"))
        return pages.select(field, "Model", [("", "choose")] + options, value, error=error,
                            hint=f"{len(listed)} models {provider} listed for this credential at {fetched['time']}.")
    if provider and models.listing(provider) is None:
        hint = (f"{provider} has no model list the Console can ask: type the model"
                + (f" (the engine's default is {default})." if default else "."))
    elif provider:
        hint = "Press Fetch models to choose from the models your credential can use, or type the model."
    else:
        hint = "Choose the provider first, or leave both empty to use the default LLM's."
    return pages.field(field, "Model", value=value or default, error=error, hint=hint)


def wrap(need, html):
    return f'<div data-need="{need}">{html}</div>'


def fieldset(entry_id, values, errors, rows, ctx, *, removable_=False, kept=None):
    """One entry's fields: provider, model (a list once fetched), credential, base URL, Codex login; its own
    Fetch models button and, for the last member of a chain, a Remove button."""
    def e(f):
        return errors.get(name(entry_id, f))
    provider = values.get("provider", "")
    slot, n = parse_id(entry_id)
    inherit = None
    if slot != "default" and not n:
        inherit = "as the retain LLM" if slot == "vision" else "as the default LLM"
    fetched = ctx.draft.models(entry_id, provider, values.get("base_url", "")) if ctx.draft and provider else None
    now = provider or (("" if not inherit else ctx.stored_effective(entry_id)))
    typed = ctx.draft.secret(entry_id, now, "api_key") if ctx.draft else None
    stored = ctx.stored_value(entry_id, now, "API_KEY")
    key_hint = ("typed: kept on the server until you apply; leave empty to keep it" if typed else
                "set: leave empty to keep it" if stored else "not set")
    login = codex_key(entry_id)
    login_hint = ("typed: kept on the server until you apply" if ctx.draft and
                  ctx.draft.secret(entry_id, provider, "codex_auth") else
                  "set: leave empty to keep it" if login in ctx.logins and entry_id not in ctx.new else "not set")
    body = (provider_select(entry_id, provider, rows, e("provider"), inherit)
            + model_field(entry_id, values.get("model", ""), provider, rows, fetched, e("model"))
            + wrap("list", f'<button type="submit" name="action" value="fetch:{escape(entry_id)}" class="secondary" data-fetch>'
                           "Fetch models</button>")
            + wrap("key key? token", pages.field(name(entry_id, "api_key"), "Credential (API key; for claude-code the "
                                                 "setup token)", kind="password", error=e("api_key"),
                                                 hint=key_hint))
            + wrap("base base?", pages.field(name(entry_id, "base_url"), "Base URL", value=values.get("base_url", ""),
                                             error=e("base_url"),
                                             hint="Where the provider's server answers, as the engine reaches it, "
                                                  "e.g. http://192.168.1.20:11434/v1; empty: the provider's own "
                                                  "address.")))
    if login is not None:
        body += wrap("codex", pages.textarea(name(entry_id, "codex_auth"), "Codex login (paste the auth.json "
                                             "`codex login` wrote)", "", error=e("codex_auth"), hint=login_hint,
                                             rows=3))
    if removable_:
        body += (f'<button type="submit" name="action" value="remove:{escape(entry_id)}" class="danger">'
                 f"Remove {escape(label(entry_id))}</button>")
    return (f'<fieldset class="llm" data-entry="{escape(entry_id)}"><legend>{escape(label(entry_id))}</legend>'
            f"{body}</fieldset>")


def entries_form(form_values, entries, errors, rows, ctx):
    """Every entry's fieldset, the hidden list of entries, and the Add choice."""
    ids = [r["id"] for r in entries]
    html = f'<input type="hidden" name="entries" value="{escape(",".join(i for i in ids if i))}">'
    html += f'<input type="hidden" name="new" value="{escape(",".join(sorted(ctx.new)))}">'
    html += '<p id="fetch-status" class="hint" role="status" aria-live="polite"></p>'
    for row in entries:
        html += fieldset(row["id"], row, errors, rows, ctx, removable_=removable(row["id"], ids))
    options = addable(ids)
    html += ('<fieldset class="llm"><legend>Add an LLM</legend>'
             + pages.select("add", "Add", options, options[0][0] if options else "",
                            hint="A failover member is tried when the LLM before it fails; a per-operation LLM "
                                 "replaces the default for that work.")
             + '<button type="submit" name="action" value="add" class="secondary">Add it</button></fieldset>')
    return not_offered_note(rows) + html


def entries_of_form(form):
    return [{"id": i, **{f: values_of(form, i)[f] for f in ("provider", "model", "base_url")}}
            for i in form_ids(form)]


def rework(form, action, ctx):
    """(form, errors) after Add, Remove or Fetch models: the form to show again, with any message at its field."""
    form, errors = dict(form), {}
    keep_typed(form, ctx)
    ids = form_ids(form)
    new = {i for i in form.get("new", "").split(",") if i}
    if action == "add":
        entry_id = form.get("add", "")
        try:
            parse_id(entry_id)
        except SynedaraError as e:
            return form, {"add": str(e)}
        if entry_id and entry_id not in ids and entry_id in {i for i, _ in addable(ids)}:
            ids.append(entry_id)
            new.add(entry_id)
            ctx.draft.drop(entry_id)
    elif action.startswith("remove:"):
        entry_id = action.partition(":")[2]
        if entry_id in ids and removable(entry_id, ids):
            ids.remove(entry_id)
            new.discard(entry_id)
            ctx.draft.drop(entry_id)
            for f in FIELDS:
                form.pop(name(entry_id, f), None)
    elif action.startswith("fetch:"):
        entry_id = action.partition(":")[2]
        if entry_id in ids:
            ctx.new = new
            try:
                fetch(form, entry_id, ctx)
            except SynedaraError as e:
                errors[name(entry_id, "model")] = str(e)
    form["entries"] = ",".join(i for i in order(ids) if i)
    form["new"] = ",".join(sorted(new & set(ids)))
    return form, errors
