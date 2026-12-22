"""`synedara install --interactive` (guide Phase 7.13): the Synedara Console's setup wizard in the terminal.

The same steps in the same order, with the wizard's own labels, choice lists and defaults, each checked by the
wizard's own check (synedara_console.wizard.CHECKS, the operations core's validation): a refused answer shows
that error and is asked again. Confirmed, the inputs are written as the wizard writes them, into a private folder
of the runtime directory, and the same install runs; the folder is removed afterwards. Declined, nothing is
installed and no setting is saved.
"""
import getpass
import shutil

from . import llm_engine
from .util import SynedaraError, info, interactive, write_env

YES_NO = [("yes", "yes"), ("no", "no")]
AGAIN = "run `synedara install --interactive` again"
NONE = "-"  # the answer that empties an optional value given before


class ProviderListError(SynedaraError):
    """The engine's provider list could not be loaded: the AI step is asked again (off needs none)."""


class TerminalStore:
    """The wizard's store, in memory: nothing is kept on disk until the summary is confirmed."""

    def __init__(self, install, runner):
        from synedara_console import llm_entries
        self.install, self.runner, self._values, self._secrets, self.provider_rows = install, runner, {}, {}, None
        self.draft = llm_entries.Draft()  # fetched model lists, in memory

    def values(self):
        return dict(self._values)

    def secrets(self):
        return dict(self._secrets)

    def save(self, values=None, secrets=None):
        self._values.update(values or {})
        self._secrets.update(secrets or {})


def input_folder(install, create=True):
    """The inputs' private folder (0700) in the runtime directory, which already holds the install's secrets."""
    folder = install.runtime / "console" / "terminal-input"
    if create:
        from synedara_console import auth
        install.runtime.mkdir(parents=True, exist_ok=True)
        install.runtime.chmod(0o700)
        auth.folder(install)
        folder.mkdir(exist_ok=True)
        folder.chmod(0o700)
    return folder


def say_error(text):
    print(f"  ! {text}", flush=True)


def text(label, default="", hint=None, optional=False):
    """The answer, or the default on Enter; `optional`: NONE empties a default given before."""
    if optional and default:
        hint = (hint + "; " if hint else "") + f"{NONE} for none"
    if hint:
        print(f"  ({hint})")
    answer = input(f"{label}" + (f" [{default}]" if default else "") + ": ").strip()
    if optional and answer == NONE:
        return ""
    return answer or default


def secret(label, kept=False):
    return getpass.getpass(f"{label} (not shown" + ("; Enter keeps the one given before" if kept else "")
                           + "): ").strip()


def choose(label, options, default=None):
    """A numbered choice list; the answer is a number, the value or its unique start; empty only with a default."""
    if not options:
        raise SynedaraError(f"{label}: there is nothing to choose from")
    for number, (_, shown) in enumerate(options, 1):
        print(f"  {number}) {shown}")
    values = [value for value, _ in options]
    while True:
        marker = f" [{values.index(default) + 1}]" if default in values else ""
        answer = input(f"{label}: choose 1-{len(options)}{marker}: ").strip()
        if not answer and default in values:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return values[int(answer) - 1]
        if answer in values:
            return answer
        starting = [value for value in values if answer and value.lower().startswith(answer.lower())]
        if len(starting) == 1:  # e.g. y for yes
            return starting[0]
        say_error(f"Choose one of 1-{len(options)}.")


def file_text(label, none=False):
    """The text of a file the operator names, or "" for none; an unreadable file is said and asked again.
    `none`: NONE is answered as None (Enter keeps what was given before)."""
    from pathlib import Path
    while True:
        path = text(label)
        if none and path == NONE:
            return None
        if not path:
            return ""
        try:
            return Path(path).expanduser().read_text()
        except (OSError, UnicodeDecodeError) as e:
            say_error(f"{path}: cannot be read ({e})")


def checked(step, store, ask_fields, fields, field_of=None):
    """Ask the step's fields (the answers given before are the defaults), check them with the wizard's own
    check, and ask the first refused field again, with its own default, until the check passes; `fields`: those
    `ask_fields` asks; `field_of`: the question a refused field is asked by."""
    from synedara_console import wizard
    form = ask_fields(None, store.values())
    while True:
        values, secrets, errors = wizard.CHECKS[step](form, store)
        if not errors:
            store.save(values={k: v for k, v in values.items() if k != "form_typed"}, secrets=secrets)
            return
        field, message = next(iter(errors.items()))
        say_error(message)
        field = field_of(field) if field_of else field
        if field not in fields:
            raise SynedaraError(f"the {step} step refused {field}, which it does not ask: {message}")
        form = ask_fields(field, {k: v for k, v in form.items() if k != field})  # its default, not the refused


def step_address(store):
    def ask(field, form):
        return {**form, "lan_url": text("Address client machines use for this server", form.get("lan_url", ""),
                                        hint="e.g. http://server.lan:8750 (the LAN listener)")}
    checked("address", store, ask, ("lan_url",))


PRIMARY_OWNED = tuple(f"HINDSIGHT_API_LLM_{k}" for k in ("PROVIDER", "MODEL", "API_KEY", "BASE_URL", "CODEX_HOME"))


def provider_options(rows):
    """The wizard's grouped provider choice as one numbered list: each offered provider with its group and line."""
    from synedara_console import llm_entries
    offered, _ = llm_entries.catalog(rows)
    return [(p, f"{p} ({label}){': ' + line if line else ''}") for group, label, _ in llm_entries.GROUPS
            for p, line, *_ in offered.get(group, [])]


def ask_model(store, form, rows):
    """The model: chosen from the list the provider gives for this credential, where it has one (as the wizard's
    Fetch models); else typed, the engine's default offered."""
    from synedara_cli import models
    from synedara_console import llm_entries, wizard
    provider = form["provider"]
    default = form.get("model") or next((r.get("default_model") or "" for r in rows if r["name"] == provider), "")
    if models.listing(provider):
        info(f"Asking {provider} for the models this credential can use ...")
        try:
            listed = llm_entries.fetch(form, "", wizard.context(store, form))
        except SynedaraError as e:
            say_error(f"The models could not be listed: {e}. Type the model.")
        else:
            ids = [m["id"] for m in listed]
            return choose("Model", [(m["id"], m["id"] + (f" — {m['name']}" if m.get("name") and m["name"] != m["id"]
                                                         else "")) for m in listed],
                          default if default in ids else None)
    return text("Model", default, hint=f"{provider} has no model list to ask: type the model")


def split_file(form, store):
    """The further-settings file of the terminal: its failover members' and per-operation LLMs' lines become their
    entries (as the wizard's fields), the rest stays further settings. <set> keeps a value given before."""
    from synedara_console import llm_entries, wizard
    try:
        env = wizard.parse_lines(form.get("extra", ""))
    except SynedaraError:
        return form  # the check says why
    previous = wizard.llm_state(store.values(), store.secrets())[0]
    env = {k: (previous[k] if v == wizard.SET and k in previous else v) for k, v in env.items()}
    entry_env = {k: v for k, v in env.items() if llm_entries.owned(k) and k not in PRIMARY_OWNED
                 and not k.endswith("CODEX_HOME") and v != wizard.SET}
    fields, _ = llm_entries.form_from_env(entry_env, form.get("provider", ""))
    for name in llm_entries.FIELDS:
        fields.pop(name, None)  # the primary's own questions
    rest = {k: v for k, v in env.items() if k not in entry_env}
    kept = {k: v for k, v in form.items() if k in ("ai", "provider", "model", "api_key", "base_url", "codex_auth")}
    return {**kept, **fields, "extra": "\n".join(f"{k}={v}" for k, v in rest.items())}


def step_ai(store):
    from synedara_console import llm_entries, wizard

    def field_of(field):
        if field in ("api_key", "codex_auth"):
            return "provider"  # without that credential, another provider may be the way on
        return "extra" if "-" in field else field  # a member's or per-operation LLM's line in the file

    def ask(field, form):
        form = dict(form)
        if field in (None, "ai"):
            form["ai"] = choose("AI", [("off", "off: store and recall"),
                                       ("on", "on: facts, consolidation, reflect, knowledge pages")],
                                form.get("ai", "off"))
        if form["ai"] != "on":
            return form
        rows = provider_rows(store)
        stored, _ = wizard.llm_state(store.values(), store.secrets())
        same = form.get("provider") == store.values().get("provider")
        if field in (None, "ai", "provider"):
            form["provider"] = choose("Provider", provider_options(rows), form.get("provider"))
            same = form["provider"] == store.values().get("provider")
            for name in ("api_key", "codex_auth", "base_url"):
                form.pop(name, None)
            needs = llm_entries.needs_of(form["provider"], rows)
            if "base" in needs or "base?" in needs:
                form["base_url"] = text("Base URL", stored.get("HINDSIGHT_API_LLM_BASE_URL", "") if same else "",
                                        hint="where its server answers, as the engine reaches it, e.g. "
                                             "http://192.168.1.20:11434/v1" if "base" in needs else
                                        "Enter for the provider's own address, or another endpoint of the same API "
                                        "(a proxy)", optional="base?" in needs)
            if {"key", "key?", "token"} & set(needs):
                form["api_key"] = secret("Setup token (`claude setup-token`)" if "token" in needs else
                                         "Credential (API key)",
                                         kept=same and bool(stored.get("HINDSIGHT_API_LLM_API_KEY")))
            if "codex" in needs:
                form["codex_auth"] = file_text("Codex login: the path of the auth.json `codex login` wrote"
                                               + (", or Enter to keep the one given before"
                                                  if same and wizard.llm_state(store.values(), store.secrets())[1]
                                                  else ""))
        if field == "base_url":
            form["base_url"] = text("Base URL", form.get("base_url", ""),
                                    hint="where its server answers, as the engine reaches it")
        if field in (None, "ai", "provider", "model", "base_url"):
            form["model"] = ask_model(store, form, rows)
        if field in (None, "ai", "extra"):
            before = wizard.masked({k: v for k, v in stored.items() if k not in PRIMARY_OWNED
                                    and not k.endswith("CODEX_HOME")})
            given = file_text("Further LLM settings (failover members, per-operation models): a file of KEY=VALUE "
                              "lines, credentials included, or Enter for "
                              + (f"the ones given before ({NONE} for none)" if before else "none"), none=True)
            form["extra"] = "" if given is None else (given or before)
            form = split_file(form, store)
            _, logins = wizard.llm_state(store.values(), store.secrets())
            for entry_id in llm_entries.form_ids(form):  # a member on openai-codex: its own login, from a file
                key = llm_entries.codex_key(entry_id)
                if entry_id and key is not None and form.get(llm_entries.name(entry_id, "provider")) == "openai-codex":
                    form[llm_entries.name(entry_id, "codex_auth")] = file_text(
                        f"Codex login of {llm_entries.label(entry_id)}: the path of the auth.json `codex login` wrote"
                        + (", or Enter to keep the one given before" if key in logins else ""))
        return form
    while True:
        try:
            checked("ai", store, ask, ("ai", "provider", "model", "base_url", "api_key", "codex_auth", "extra"),
                    field_of)
        except ProviderListError as e:
            say_error(f"{e}. Choose AI off, or on to load the list again.")
            continue
        values = store.values()
        if values.get("ai") != "on" or values.get("provider") == "openai-codex" \
                or wizard.llm_state(values, store.secrets())[1]:
            return  # a Codex login is verified during the install, inside the engine (as in the wizard)
        if choose("Test the connection now?", YES_NO, "yes") == "no" or connection_works(store, wizard):
            return
        say_error("The connection test failed (above); change the AI settings.")


def provider_rows(store):
    if store.provider_rows is None:
        info("Loading the engine's provider list (the engine image may be downloaded first) ...")
        try:
            rows = llm_engine.providers(store.install, store.runner)
        except SynedaraError as e:
            raise ProviderListError(f"The engine's provider list could not be loaded: {e}") from e
        if not rows:
            raise ProviderListError("The engine image lists no LLM provider (see `synedara llm providers`)")
        store.provider_rows = rows
    return store.provider_rows


def connection_works(store, wizard):
    env = input_folder(store.install) / "test-llm.env"
    try:
        write_env(env, wizard.llm_values(store.values(), store.secrets()), header="Connection test. Never print it.")
        rows = llm_engine.test(store.install, store.runner, store.values()["provider"], env)
    except SynedaraError as e:
        say_error(f"The connection test did not run: {e}")
        return False
    finally:
        env.unlink(missing_ok=True)
    return llm_engine.print_rows(rows) == 0


def step_banks(store):
    # A terminal shows one question at a time: the file first, so that Enter leads to the lines.
    def ask(field, form):
        if field in (None, "banks_json"):
            form = {**form, "banks_json": file_text(
                "A full banks file (JSON; the example docs/examples/banks.json shows every key): its path, or "
                "Enter to type the banks here")}
            if form["banks_json"]:
                return form
        print("  One bank per line: id: mission | purpose (mission and purpose optional); at least one, then an "
              "empty line to finish.")
        lines = []
        while True:
            line = input("  bank: ").strip()
            if not line:
                break
            lines.append(line)
        return {**form, "banks": "\n".join(lines)}
    checked("banks", store, ask, ("banks", "banks_json"))


def step_rules(store):
    def ask(field, form):
        return {**form, "rules": file_text("A file with the agent rules (what every connected agent should store and "
                                           "recall), or Enter for none")}
    checked("rules", store, ask, ("rules",))


def step_access(store):
    from synedara_console import access_page, wizard

    def ask(field, form):
        form = dict(form)
        if field in (None, "access"):
            form["access"] = choose("Access", [("local", "local: LAN only"),
                                               ("online", "online: also web assistants over the internet")],
                                    form.get("access", "local"))
        if form["access"] != "online":
            return form
        for name, _, label in wizard.ONLINE_FIELDS:
            if field in (None, "access", name):
                form[name] = text(label, form.get(name, ""), hint=access_page.HINTS[name])
        if field in (None, "access", "proxy_where"):
            form["proxy_where"] = choose("Your reverse proxy or tunnel endpoint runs", wizard.PROXY_CHOICES,
                                         form.get("proxy_where", "this"))
        if form["proxy_where"] == "other":
            if field in (None, "access", "proxy_where", "public_bind"):
                form["public_bind"] = text("This server's address for the proxy (an IP address of this server, "
                                           "or 0.0.0.0 for every one)", form.get("public_bind", ""))
            if field in (None, "access", "proxy_where", "proxy_address"):
                form["proxy_address"] = text("The proxy's IP address (optional; empty: any private-network "
                                             "address)", form.get("proxy_address", ""), optional=True)
        return form

    def ask_with_logins(field, form):
        form = ask(field, form)
        stored = store.secrets().get("logins") or {}
        for name, (key, minimum, spaces, twice) in wizard.LOGINS.items():
            if name == "oauth_password" and form.get("access") != "online":
                continue
            if field not in (None, "access", name):
                continue
            label = {"admin_ui_key": "Admin UI key (you type it to sign in to the admin UI; at least 12 characters, "
                                     "no spaces)",
                     "oauth_password": f"Sign-in password of {wizard.MCP_USER} for web assistants (at least 12 "
                                       "characters)",
                     "import_tenant_key": "Tenant API key of an install this one replaces (Enter: a new one)",
                     "import_mcp_token": "MCP token of an install this one replaces (Enter: a new one)"}[name]
            form[name] = secret(label, kept=bool(stored.get(key)))
            if twice and form[name]:
                form[name + "2"] = secret(label.split(" (")[0] + " again")
        return form

    def field_of(field):
        return field[:-1] if field in ("admin_ui_key2", "oauth_password2") else field
    checked("access", store, ask_with_logins, ("access",) + tuple(name for name, _, _ in wizard.ONLINE_FIELDS)
            + ("proxy_where",) + tuple(name for name, _ in wizard.PROXY_FIELDS) + tuple(wizard.LOGINS), field_of)


def step_schedules(store):
    def ask(field, form):
        form = dict(form)
        if field in (None, "schedule"):
            form["schedule"] = choose("Daily guard and check, and the LLM watch every 5 minutes",
                                      [("on", "on"), ("off", "off")],
                                      form.get("schedule", "on"))
        form["guard"] = form.get("guard") or "30 3 * * *"  # the wizard's defaults (its form always holds them)
        form["check"] = form.get("check") or "0 4 * * *"
        if form["schedule"] == "on":
            if field in (None, "schedule", "guard"):
                form["guard"] = text("Guard time (cron)", form["guard"])
            if field in (None, "schedule", "check"):
                form["check"] = text("Check time (cron)", form["check"])
        return form
    checked("schedules", store, ask, ("schedule", "guard", "check"))


STEPS = {"address": step_address, "ai": step_ai, "banks": step_banks, "rules": step_rules, "access": step_access,
         "schedules": step_schedules}


def ask_all(store):
    """The wizard's steps and its summary; True when the operator confirms the install."""
    from synedara_console import wizard
    for name, label in wizard.STEPS:
        print(f"\n== {label}", flush=True)
        if name == "summary":
            for line in wizard.summary_lines(store.values(), store.secrets(), store.install):
                print(f"  {line}")
        else:
            STEPS[name](store)
    return choose("Install with these settings?", YES_NO, None) == "yes"


def run(install, runner, args):
    from synedara_console import wizard
    from . import lifecycle
    from . import main as cli
    if not interactive():
        raise SynedaraError("install --interactive needs a terminal; without one, give the settings as options "
                            "(docs/guide.md), or run `synedara install` and finish the setup in the Synedara Console")
    if args.reinstall or args.schedule is not None or args.accept_bank_diff \
            or any(getattr(args, k, None) for k in lifecycle.SETTING_OPTIONS):
        raise SynedaraError("install --interactive takes no other option: the answers come from its questions")
    state = install.state() if install.exists() else {}
    if install.exists() and not state.get("bare") and state.get("installed_version"):
        raise SynedaraError(f"an install already exists at {install.runtime}; use `synedara configure` or the "
                            "Synedara Console")
    shutil.rmtree(input_folder(install, create=False), ignore_errors=True)  # left by a run that was killed
    store = TerminalStore(install, runner)
    try:
        try:
            confirmed = ask_all(store)
        except EOFError:
            raise SynedaraError("not installed: the input ended before the last answer", code=2) from None
        if not confirmed:
            raise SynedaraError("not installed: no setting was saved", code=2)
        options = wizard.write_inputs(store, input_folder(install))
        argv = ["--runtime-dir", str(install.runtime), "install", "--settings", options["settings"],
                "--banks-file", options["banks_file"], "--instructions", options["instructions"],
                "--schedule" if options["schedule"] else "--no-schedule"]
        if install.exists() and not state.get("bare"):
            argv.append("--reinstall")  # a first install that stopped: its own stack may hold the ports
        if options.get("llm_env"):
            argv += ["--llm-env", options["llm_env"]]
        for login in options.get("codex_login", []):
            argv += ["--codex-login", login]
        if options.get("secrets_file"):
            argv += ["--secrets-file", options["secrets_file"]]
        return lifecycle.cmd_install_from_args(install, runner, cli.parser().parse_args(argv), again=AGAIN)
    finally:
        shutil.rmtree(input_folder(install, create=False), ignore_errors=True)
