"""install, configure, up, down, status, uninstall."""
import datetime
import http.client
import json
import os
import shutil
import stat
import time
import uuid

from . import alerts, banks as bankfile, clients, instructions, llm, preflight, schedule
from .api import Api
from .settings import (CONSOLE_KEYS, LLM_PREFIXES, PASS_THROUGH_PREFIX, REPO, SECRET_NAME, check_known,
                       complete_secrets, validate, validate_pass_through)
from .stack import EMBEDDINGS, ENGINE, AUTH, GATEWAY, Stack, banks_set, setup_missing
from .util import (SynedaraError, asked, confirm, info, read_env, record_change, record_preview, session, warn,
                   write_env, write_text_atomic)

CHECK_DOCUMENT = "synedara-install-check"


def parse_assignments(items, what):
    values = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise SynedaraError(f"{what}: expected KEY=VALUE, got {item!r}")
        values[key.strip()] = value
    return values


def parse_banks(items):
    return [(bank_id.strip(), mission.strip()) for bank_id, _, mission in (i.partition("=") for i in items or [])]


def gather_settings(install, args, current):
    """Current settings < settings file < --set, then checked; nothing is asked. Returns (settings, banks, own):
    own are the settings set for the install (settings.env's, and those given now, also when equal to a default)."""
    settings = dict(current)
    keys = set(install.own_settings()) | {"SYNEDARA_BANKS"}
    if args.settings:
        given = read_env(args.settings)
        check_known(given, f"--settings {args.settings}")
        settings.update(given)
        keys |= set(given)
    assigned = parse_assignments(args.set, "--set")
    check_known(assigned, "--set")
    settings.update(assigned)
    keys |= set(assigned)
    banks = install.banks()
    if args.banks_file:
        banks = bankfile.load_file(args.banks_file)
    for bank_id, mission in parse_banks(args.bank):
        banks = bankfile.merge_mission(banks, bank_id, mission)
    removed = set(getattr(args, "remove_bank", None) or [])
    banks = [b for b in banks if b["id"] not in removed]
    # Questions in a terminal are `install --interactive`'s (the setup wizard's steps, terminal_setup.py).
    settings = validate(settings, banks)
    return settings, banks, {k: settings[k] for k in sorted(keys)}  # sorted: an unchanged file stays the same


def private_env_file(path, option):
    """A KEY=VALUE file that holds secrets: refused unless no group or other permission bit is set."""
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError as e:
        raise SynedaraError(f"{option} {path}: {e}")
    if mode & 0o077:
        raise SynedaraError(f"{option} {path}: mode {mode:04o}; it holds secrets, so it must be 0600 or stricter "
                            f"(chmod 600 {path})")
    return read_env(path)


def gather_pass_through(args):
    """(engine, llm) settings from the options, checked before anything is written. Secret values come
    only from files; a credential-like name on the command line is refused (guide 6.2)."""
    engine_argv = parse_assignments(getattr(args, "engine_setting", None), "--engine-setting")
    llm_argv = parse_assignments(getattr(args, "llm_setting", None), "--llm-setting")
    for option, values, file_option in (("--engine-setting", engine_argv, "--engine-env"),
                                        ("--llm-setting", llm_argv, "--llm-env")):
        for key in values:
            if SECRET_NAME.search(key):
                raise SynedaraError(f"{option} {key}: a credential never goes on the command line; put it in a "
                                    f"file given with {file_option} FILE (mode 0600)")
    engine = {**(private_env_file(args.engine_env, "--engine-env") if getattr(args, "engine_env", None) else {}),
              **engine_argv}
    llm_file = {}
    if getattr(args, "llm_env", None):
        llm_file = read_env(args.llm_env)
        if stat.S_IMODE(os.stat(args.llm_env).st_mode) & 0o077:
            warn(f"--llm-env {args.llm_env} is readable by other users; it holds credentials (chmod 600)")
    llm_values = {**llm_file, **llm_argv}
    validate_pass_through(engine, (PASS_THROUGH_PREFIX,), "--engine-setting/--engine-env")
    validate_pass_through(llm_values, LLM_PREFIXES, "--llm-setting/--llm-env")
    overlap = set(engine) & set(llm_values)
    if overlap:
        raise SynedaraError(f"set in both engine and LLM settings: {', '.join(sorted(overlap))}")
    return engine, llm_values


def check_login_clash(llm_values, logins):
    """A login's CODEX_HOME setting given otherwise too: refused before anything is written."""
    clash = [llm.env_key(k) for k, _ in logins
             if llm.env_key(k) in llm_values and llm_values[llm.env_key(k)] != llm.container_path(k)]
    if clash:
        raise SynedaraError(f"set by --codex-login, also given otherwise: {', '.join(clash)}")


def gather_unsets(install, args, engine, llm_values):
    """(engine keys, LLM keys) to remove: each must be set now, and not also be set in the same run."""
    unsets = []
    for option, keys, current, given in (
            ("--unset-engine-setting", getattr(args, "unset_engine_setting", None), install.engine_env_file, engine),
            ("--unset-llm-setting", getattr(args, "unset_llm_setting", None), install.llm_env_file, llm_values)):
        present = read_env(current)
        for key in keys or []:
            if key in given:
                raise SynedaraError(f"{option} {key}: {key} is both set and unset in this run; give one")
            if key not in present:
                raise SynedaraError(f"{option} {key}: {key} is not set")
        unsets.append(list(keys or []))
    return unsets


def write_pass_through(install, runner, settings, engine, llm_values, logins, unset_engine=(), unset_llm=()):
    """engine.env and engine-llm.env (0600), and the Codex logins with the settings that point at them."""
    if logins:
        image = settings.get("SYNEDARA_ENGINE_IMAGE_OVERRIDE") or settings["SYNEDARA_ENGINE_IMAGE_PIN"]
        llm_values = {**llm_values, **llm.place_logins(install, runner, image, logins)}
        info("  Codex login(s) imported: " + ", ".join(k or "primary" for k, _ in logins))
    if engine or unset_engine:
        values = {k: v for k, v in {**read_env(install.engine_env_file), **engine}.items() if k not in unset_engine}
        write_env(install.engine_env_file, values,
                  header="Further engine settings, passed through unchanged (guide §6.8).")
    if llm_values or unset_llm:
        values = {k: v for k, v in {**read_env(install.llm_env_file), **llm_values}.items() if k not in unset_llm}
        write_env(install.llm_env_file, values, header="ai=on: LLM settings and credentials. Never print this file.")
    for key in [*unset_engine, *unset_llm]:
        info(f"  setting {key} removed")
    removed_logins = llm.logins_of(unset_llm, install.state().get("codex_logins", []))
    if removed_logins:  # a Codex login whose CODEX_HOME setting is removed goes with it
        image = settings.get("SYNEDARA_ENGINE_IMAGE_OVERRIDE") or settings["SYNEDARA_ENGINE_IMAGE_PIN"]
        llm.remove_logins(install, runner, image, removed_logins)
        info("  Codex login(s) removed: " + ", ".join(k or "primary" for k in removed_logins))


def save_instructions(install, text):
    """The operator's agent instructions (an empty file clears them); clients pick them up at connect,
    update and set (guide 6.7)."""
    if text is None:
        return
    write_text_atomic(install.instructions_file, text + ("\n" if text else ""), 0o600)
    info("  agent instructions " + ("saved" if text else "cleared")
         + "; clients get them at `synedara-client connect`, `update` or `set`")


def cmd_instructions(install, runner, args):
    """Print the agent instructions: as coding agents get them, or (--web) for a web assistant."""
    if not install.exists():
        raise SynedaraError(f"no install at {install.runtime}")
    if getattr(args, "set", None):
        text = instructions.read_operator_file(args.set, "--set")
        old = install.instructions_file.read_bytes() if install.instructions_file.exists() else None
        save_instructions(install, text)
        try:
            instructions.render(install, install.settings(), install.secrets())  # the gateway serves it as it is
        except (OSError, KeyError, SynedaraError) as e:
            if old is None:
                install.instructions_file.unlink(missing_ok=True)
            else:
                write_text_atomic(install.instructions_file, old.decode("utf-8"), 0o600)
            raise SynedaraError(f"the instructions could not be served ({e}); the saved ones are unchanged")
        record_change("agent instructions " + ("saved" if text else "cleared"))
        return 0
    print(instructions.compose(install, install.settings(), web=args.web), end="")
    return 0


# --- embeddings and banks ----------------------------------------------------------------

def init_embeddings(stack, settings):
    """Pull the model, refuse unpinned or different weights, set num_thread (embeddings/init.sh)."""
    result = stack.exec(EMBEDDINGS, ["sh", "/opt/synedara-embeddings/init.sh"], check=False, timeout=1800, env={
        "SYNEDARA_EMBEDDINGS_MODEL": settings["SYNEDARA_EMBEDDINGS_MODEL"],
        "SYNEDARA_EMBEDDINGS_MODEL_DIGEST": settings["SYNEDARA_EMBEDDINGS_MODEL_DIGEST"],
        "SYNEDARA_EMBEDDINGS_CPUS": settings["SYNEDARA_EMBEDDINGS_CPUS"],
    })
    seen = next((line.split(" ", 1)[1] for line in reversed((result.stdout or "").splitlines())
                 if line.startswith("weights ")), None)
    if result.returncode == 3:
        raise SynedaraError(f"the embedding model weights are not pinned yet. Seen on this pull: {seen}. "
                            "Record it as SYNEDARA_EMBEDDINGS_MODEL_DIGEST in stack/images.env (a reviewed "
                            "commit) and re-run.")
    if result.returncode != 0:
        raise SynedaraError(f"embeddings init failed:\n{(result.stderr or result.stdout or '').strip()}")
    return seen


def store_and_recall(api, bank_id, ai_on):
    """Store a test memory in an empty bank, recall it, and always delete it; an error names the bank, the cause
    and what happened to the test document."""
    # A fact with a unique code: with AI on the engine stores what its LLM extracts, in its own words. A per-item
    # retain strategy would skip the LLM, but it must be a key of the bank's own retain_strategies (http.py:1285).
    code = uuid.uuid4().hex[:12]
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    fact = f"The Synedara install check on {today} recorded the verification code {code}."
    failure = None
    try:
        try:
            api.retain(bank_id, fact, CHECK_DOCUMENT)
        except SynedaraError as e:
            failure = f"storing the test memory failed: {e}"
        else:
            try:
                result = api.recall(bank_id, fact)
            except SynedaraError as e:
                failure = f"recalling the test memory failed: {e}"
            else:
                texts = [r.get("text", "") for r in (result or {}).get("results", [])]
                if not any(code in t.lower() for t in texts):
                    failure = "stored a test memory but recall did not return it" + (
                        "; with AI on the engine's LLM extracts facts from it first: see \"Extract facts\" in "
                        "`docker logs synedara-engine`" if ai_on else "")
    finally:
        try:
            cleanup = ("test document deleted" if api.delete_document_if_present(bank_id, CHECK_DOCUMENT)
                       else "no test document was stored")
            cleaned = True
        except SynedaraError as e:
            cleanup = (f"the test document {CHECK_DOCUMENT} could not be deleted ({e}); delete it in Hindsight's "
                       f"admin UI (bank {bank_id}, Documents) before the next install")
            cleaned = False
    if failure or not cleaned:
        raise SynedaraError(f"bank {bank_id}: " + "; ".join(filter(None, [failure, cleanup])))


def verify(api, banks, settings, install, runner):
    """Without side effects on real data (guide 6.3): an empty bank gets a store and recall, a bank that
    holds data only read-only checks; the LLM is checked by the provider verification, never a reflect."""
    api.health()
    api.list_banks()  # authenticated: proves the tenant key, /health alone is unauthenticated
    for bank in banks:
        stats = api.bank_stats(bank["id"])
        if stats.get("total_documents") or stats.get("total_nodes"):
            api.recall(bank["id"], "synedara install check")
            info(f"  bank {bank['id']}: holds data; read-only checks (stats, recall) OK")
            continue
        store_and_recall(api, bank["id"], settings["SYNEDARA_AI"] == "on")
        info(f"  bank {bank['id']}: empty; store and recall OK")
    if settings["SYNEDARA_AI"] == "on":
        from .operations import provider_results
        results = provider_results(install, runner, settings)
        for level, message in results:
            (warn if level == "WARNING" else info)(f"  {message}")
        failed = [m for level, m in results if level == "FAIL"]
        if failed:
            raise SynedaraError("LLM verification failed:\n  - " + "\n  - ".join(failed))


# --- commands ----------------------------------------------------------------------------

SETTING_OPTIONS = ("settings", "set", "banks_file", "bank", "instructions", "secrets_file", "engine_setting",
                   "engine_env", "llm_setting", "llm_env", "codex_login")


def is_bare(args):
    """`install` with no setting options (guide 7.3): the bare install, set up in the Synedara Console."""
    return not args.reinstall and args.schedule is None and not any(getattr(args, k, None) for k in SETTING_OPTIONS)


def cmd_bare_install(install, runner):
    """Preflight, the runtime directory and secrets, then the Synedara Console with a setup code; nothing is
    asked, pulled or started, and no schedule is written. The setup wizard completes it with an install."""
    if install.exists():
        raise SynedaraError(f"an install already exists at {install.runtime}" + (
            "; finish the setup in the Synedara Console" if install.state().get("bare") else
            "; use `synedara configure`, or --reinstall to run the install steps again on it"))
    settings = install.settings()
    info("Preflight ...")
    problems = preflight.run(settings, runner)
    if problems:
        raise SynedaraError("preflight failed:\n  - " + "\n  - ".join(problems))
    install.runtime.mkdir(parents=True, exist_ok=True)
    install.runtime.chmod(0o700)
    install.save_secrets(complete_secrets(install.secrets(), {}, settings["SYNEDARA_ACCESS"]))
    install.save_settings({})
    install.save_state(bare=True, installed_version=(REPO / "VERSION").read_text().strip())
    start_console(install, runner, bare=True)
    info("\nThe setup continues in the browser: open the Synedara Console, create its admin account with the code "
         "above, then follow the setup wizard. Nothing else has been installed or started yet.")
    return 0


def cmd_install(install, runner, args):
    if getattr(args, "interactive", False):
        from . import terminal_setup
        return terminal_setup.run(install, runner, args)
    if is_bare(args):
        return cmd_bare_install(install, runner)
    return cmd_install_from_args(install, runner, args)


def cmd_install_from_args(install, runner, args, again=None):
    """The install pipeline (the CLI's options, the setup wizard's inputs, or the terminal setup's): a failing
    step stops it, named, with what to do next (guide 7.13); `again`: how its caller runs it again."""
    progress = {"step": None, "completing": False}
    try:
        return run_install(install, runner, args, progress)
    except SynedaraError as e:
        if progress["step"] is None:
            raise  # the inputs were refused, or the step's error names its own next action
        if again is None and progress["completing"] and session() is not None:
            again = "apply the setup again in the Synedara Console (its values are kept)"
        elif again is None and (progress["completing"] or progress["step"] == "preflight"):
            again = "run the same install again"
        elif again is None:
            again = "run the same install again with --reinstall"
        raise SynedaraError(f"install stopped at: {progress['step']}: {e}\nNext: fix it, then {again}.",
                            code=e.code) from e


def run_install(install, runner, args, progress):
    completing = install.state().get("bare", False) if install.exists() else False
    if install.exists() and not args.reinstall and not completing:
        raise SynedaraError(f"an install already exists at {install.runtime}; use `synedara configure`, "
                            "or --reinstall to run the install steps again on it")
    install.runtime.mkdir(parents=True, exist_ok=True)
    install.runtime.chmod(0o700)
    settings, banks, own = gather_settings(install, args, install.settings())
    engine, llm_values = gather_pass_through(args)
    logins = llm.read_logins(args.codex_login)
    check_login_clash(llm_values, logins)
    operator_text = instructions.read_operator_file(args.instructions) if args.instructions else None
    progress.update(step="preflight", completing=completing)
    info("Preflight ...")
    # Completing a bare install: the Synedara Console holds its own port, every other one is checked, unless an
    # earlier attempt left this install's own stack running (its ports are then this install's, as at --reinstall).
    own_stack = completing and bool(Stack(install, runner).inspect(GATEWAY))
    problems = preflight.run(settings, runner, skip_ports=args.reinstall or own_stack,
                             skip=("Synedara Console",) if completing else ())
    if problems:
        raise SynedaraError("preflight failed:\n  - " + "\n  - ".join(problems))
    progress["step"] = "writing the install's files"
    imported = read_env(args.secrets_file) if args.secrets_file else {}
    secrets = complete_secrets(install.secrets(), imported, settings["SYNEDARA_ACCESS"])
    install.save_settings(own)
    install.save_secrets(secrets)
    write_pass_through(install, runner, settings, engine, llm_values, logins)
    save_instructions(install, operator_text)
    stack = Stack(install, runner)
    stack.render(settings, secrets)
    progress["step"] = "pulling images"
    info("Pulling images ...")
    stack.compose(settings, "pull", timeout=3600)
    progress["step"] = "starting embeddings"
    info("Starting embeddings ...")
    stack.compose(settings, "up", "-d", "embeddings")
    stack.wait_healthy(EMBEDDINGS, timeout=300)
    weights = init_embeddings(stack, settings)
    info(f"  embedding model weights {weights}")
    progress["step"] = "starting the stack"
    info("Starting the stack ...")
    stack.compose(settings, "up", "-d", "--remove-orphans")
    stack.wait_serving()
    if settings["SYNEDARA_ACCESS"] == "online":
        stack.wait_healthy(AUTH, timeout=600)
        from .realm import ensure_realm
        if ensure_realm(stack, settings, secrets):
            restart_mcp(install, stack, settings)  # it loads the realm's keys at start
        check_mcp_edge(settings)
    api = Api.for_install(install, settings, secrets)
    progress["step"] = "banks"
    info("Banks ...")
    schema = bankfile.validate_remote(api, banks, settings, secrets, read_env(install.engine_env_file))
    install.save_banks(banks)  # only a validated banks file is saved; check and guard read it
    instructions.render(install, settings, secrets)  # its bank table comes from the saved banks file
    bankfile.apply(api, banks, secrets, schema, accept=args.accept_bank_diff)
    progress["step"] = "verifying"
    info("Verifying ...")
    verify(api, banks, settings, install, runner)
    install.save_state(embeddings_weights=weights, engine_image=stack.config(settings)["services"]["engine"]["image"])
    progress["step"] = "the schedule"
    if args.schedule or (args.schedule is None and
                         asked("Install the schedule: the daily guard and check, and the LLM watch every 5 minutes (crontab)?",
                               "schedule")):
        schedule.install(install, runner, settings)
        info("Daily guard and check, and the LLM watch, scheduled.")
    else:
        info("Daily guard and check, and the LLM watch, NOT scheduled (run `synedara schedule install` to add them).")
    # Installed from here on (`install --interactive` refuses to run again); completing stays bare until the end.
    install.save_state(installed_version=(REPO / "VERSION").read_text().strip())
    # Completing a bare install is applied again after a failure; otherwise the error names its own next actions.
    progress["step"] = "starting the Synedara Console" if completing else None
    start_console(install, runner, completing=completing)
    if completing:
        install.save_state(bare=False)  # last: a failure before it leaves the setup wizard to apply again
        from synedara_console import wizard
        wizard.clear(install)
    install.save_state(access_applied=settings["SYNEDARA_ACCESS"])
    print_manual_steps(settings)
    return 0


def start_console(install, runner, bare=False, completing=False):
    """The Synedara Console (guide 7.0): started now, and at boot and after a crash from now on."""
    from synedara_console import auth, service
    try:
        service.start(install)
        service.enable(install, runner)  # cron's per-minute check only once this start has finished
    except SynedaraError as e:
        if completing:
            raise SynedaraError(f"the Synedara Console did not start: {e}")  # the install's Next applies
        raise SynedaraError(("the runtime directory and secrets are ready" if bare else "the install is complete")
                            + f", but the Synedara Console did not start: {e}. Fix it, then run "
                            "`synedara console enable`, `synedara console start` and `synedara console reset-password` "
                            "(for the setup code of its admin account)")
    if not auth.Accounts(install).exists():
        code = auth.Accounts(install).new_setup_code()
        info(f"\nCreate the Synedara Console's admin account at {service.address(install)}/setup with this one-time "
             f"code (valid {auth.SETUP_CODE_HOURS} hours):\n  {code}")


def print_manual_steps(settings):
    lan = settings.get("SYNEDARA_LAN_URL") or f"http://<this-host>:{settings['SYNEDARA_LAN_PORT']}"
    info("\nInstalled. Remaining manual steps:")
    if settings["SYNEDARA_ACCESS"] == "online":
        info(f"  - point the proxy or tunnel for {settings['SYNEDARA_MCP_HOSTNAME']} and "
             f"{settings['SYNEDARA_AUTH_HOSTNAME']} (TLS terminated there) at "
             f"{settings['SYNEDARA_PUBLIC_BIND']}:{settings['SYNEDARA_PUBLIC_PORT']}")
    info(f"  - on each client machine: run `synedara client enroll` here, then the command it prints "
         f"(server {lan})")


def cmd_configure(install, runner, args):
    if not install.exists():
        raise SynedaraError(f"no install at {install.runtime}; run `synedara install` first")
    expected = getattr(args, "if_banks_unchanged", None)
    if expected and not getattr(args, "preview", False) and bankfile.file_digest(install.banks_file) != expected:
        raise SynedaraError("the banks changed after the preview (another change was applied first); nothing was "
                            "written: preview the change again")
    before, before_own = install.settings(), install.own_settings()
    before_banks = install.banks()
    before_secrets = install.secrets()
    settings, banks, own = gather_settings(install, args, before)
    engine, llm_values = gather_pass_through(args)
    unset_engine, unset_llm = gather_unsets(install, args, engine, llm_values)
    logins = llm.read_logins(args.codex_login)
    check_login_clash(llm_values, logins)
    operator_text = instructions.read_operator_file(args.instructions) if args.instructions else None
    secrets = complete_secrets(before_secrets, read_env(args.secrets_file) if args.secrets_file else {},
                               settings["SYNEDARA_ACCESS"])
    rotations = pending_rotations(install, settings, before_secrets, secrets)
    if any(before.get(k) != settings.get(k) for k in CONSOLE_KEYS):
        rotations["console_restart"] = True
    rewrite_schedule = schedule_needs_rewrite(install, runner, settings)  # also checks the new lines
    new_ids = [b["id"] for b in banks if b["id"] not in {x["id"] for x in before_banks}]
    prune = prune_set(args, banks)  # its refusals come before anything is written
    if getattr(args, "leave_bank_diff", False) and (args.banks_file or any(
            bank_id in {b["id"] for b in before_banks} for bank_id, _ in parse_banks(args.bank))):
        raise SynedaraError("--leave-bank-diff is for a change of settings only; a changed banks file or bank is "
                            "applied (without it)", code=2)
    if getattr(args, "preview", False):
        return preview_configure(install, runner, before, settings, before_banks, banks, before_secrets, secrets,
                                 engine, llm_values, unset_engine, unset_llm, logins, operator_text, rotations,
                                 rewrite_schedule, new_ids, prune, getattr(args, "leave_bank_diff", False))
    # Validate the banks file against the engine before anything is saved or applied, reached with the
    # settings and secrets it runs with now. A stopped engine is started first with that configuration.
    running = Api.for_install(install, before, install.secrets())
    try:
        running.health()
    except SynedaraError:
        info("The engine is not running: starting the stack with the current configuration to validate the banks "
             "file (it stays running) ...")
        current = Stack(install, runner)
        current.render(before, install.secrets())
        current.compose(before, "up", "-d", engine_image=pending_engine_change(install, current, before)[0])
        current.wait_serving()
    schema = bankfile.validate_remote(running, banks, settings, secrets,
                                      engine_settings_after(install, engine, unset_engine))
    aliases = alias_collisions(running, new_ids)
    if aliases:
        raise SynedaraError("these new bank ids are already aliases of other banks: " + ", ".join(aliases))
    check_new_listeners(before, settings, runner)
    # Rotations are found by comparing stored secrets with new ones; remember them until applied, so a
    # configure that fails after saving still applies them on the next run.
    install.save_state(pending=rotations)
    install.save_settings(own)
    install.save_banks(banks)
    install.save_secrets(secrets)
    write_pass_through(install, runner, settings, engine, llm_values, logins, unset_engine, unset_llm)
    save_instructions(install, operator_text)
    stack = Stack(install, runner)
    mounted = mcp_files(install)
    stack.render(settings, secrets)
    if before["SYNEDARA_ACCESS"] == settings["SYNEDARA_ACCESS"] == "online" and mcp_files(install) != mounted:
        rotations = install.save_state(pending={**rotations, "mcp_restart": True})["pending"]
    if before["SYNEDARA_ACCESS"] == "online" and settings["SYNEDARA_ACCESS"] == "local":
        # The online services are not in the local files any more; remove them explicitly.
        stack.compose(before, "rm", "-s", "-f", "auth", "mcp", check=False)
    # A new engine image is reached only through `upgrade` (backup, snapshot, rollback):
    # configure keeps the engine on the image it runs now.
    keep, target = pending_engine_change(install, stack, settings)
    stack.compose(settings, "up", "-d", "--remove-orphans", engine_image=keep)  # recreates only what changed
    if before.get("SYNEDARA_EMBEDDINGS_CPUS") != settings.get("SYNEDARA_EMBEDDINGS_CPUS"):
        init_embeddings(stack, settings)  # the model's thread count follows its CPUs
    if rotations.get("mcp_restart"):
        restart_mcp(install, stack, settings)
        rotations = {**rotations, "mcp_restart": False}
    stack.wait_serving()
    if settings["SYNEDARA_ACCESS"] == "online":
        stack.wait_healthy(AUTH, timeout=600)
        from .realm import ensure_realm
        created = ensure_realm(stack, settings, secrets, password_changed=rotations["oauth_password"])
        rotations = install.save_state(pending={**rotations, "oauth_password": False})["pending"]
        if created or before["SYNEDARA_ACCESS"] != "online":
            restart_mcp(install, stack, settings)  # it loads the realm's keys at start
        check_mcp_edge(settings)
    api = Api.for_install(install, settings, secrets)
    left = bankfile.apply(api, banks, secrets, schema, accept=args.accept_bank_diff, prune=prune,
                          leave=getattr(args, "leave_bank_diff", False))
    bankfile.rotate_webhook_secrets(api, banks, secrets, rotations["webhook_secrets"])
    if rotations.get("console_restart"):
        restart_console(install, before_own)
    install.save_state(pending={})
    if not left:
        install.accepted_bank_diff_file.unlink(missing_ok=True)  # the banks file is the truth again
    if rewrite_schedule:
        schedule.install(install, runner, settings)
        info("  schedule (guard, check, LLM watch) rewritten")
        record_change("schedule rewritten")
    removed = {b["id"] for b in before_banks} - {b["id"] for b in banks}
    for bank_id in sorted(removed):
        info(f"  bank {bank_id}: removed from the list; its data is kept (read-only now)")
    if keep:
        info(f"The engine keeps running {keep}. Run `synedara upgrade` to move it to {target} safely.")
    install.save_state(access_applied=settings["SYNEDARA_ACCESS"])
    info("Configured.")
    return 0


def unlist_bank(install, runner, bank_id):
    """Take one bank off the list (bank delete): the banks file, SYNEDARA_BANKS and the engine's allowlist.
    Nothing else of configure runs, so differences of other banks neither block nor change anything."""
    banks = [b for b in install.banks() if b["id"] != bank_id]
    settings = validate(install.settings(), banks)
    install.save_banks(banks)
    install.save_settings({**install.own_settings(), "SYNEDARA_BANKS": settings["SYNEDARA_BANKS"]})
    stack = Stack(install, runner)
    stack.render(settings, install.secrets())  # the agents' bank table too
    keep, _ = pending_engine_change(install, stack, settings)
    stack.compose(settings, "up", "-d", "--remove-orphans", engine_image=keep)
    stack.wait_serving()
    record_change(f"bank {bank_id}: removed from the list")


def check_new_listeners(before, settings, runner):
    """Preflight for what changes: listeners the install did not hold before (switching to online, a moved
    port) must be free; those it held are in use by its own stack and the Console. Switching to online also
    checks the host for online's needs."""
    held = {port for _, _, port in preflight.listeners(before)}  # whatever the bind: the stack holds the port
    if settings["SYNEDARA_ACCESS"] == "online" and before["SYNEDARA_ACCESS"] != "online":
        problems = preflight.run(settings, runner, held=held)
    else:
        problems = [f"{name} port {bind}:{port} is in use" for name, bind, port in preflight.listeners(settings)
                    if port not in held and not preflight.port_free(bind, port)]
    if problems:
        raise SynedaraError("preflight failed:\n  - " + "\n  - ".join(problems))


def restart_console(install, before_own):
    """The Console reads its listener and HTTPS settings at start: restarted on them when it runs. When it does
    not come back, the settings it last listened with are restored (those this run found, for a Console started
    before they were recorded) and it starts on those, so it stays in reach."""
    from synedara_console import service
    if not service.running_pid(install):
        return
    service.stop(install)
    try:
        service.start(install)
    except SynedaraError as e:
        previous = service.started_on(install)
        if previous is None:
            previous = {k: before_own[k] for k in CONSOLE_KEYS if k in before_own}
        else:  # the values it listened with; one equal to its default stays out of the install's own settings
            defaults = install.defaults()
            previous = {k: v for k, v in previous.items() if v != defaults.get(k, "")}
        own = {k: v for k, v in install.own_settings().items() if k not in CONSOLE_KEYS}
        install.save_settings({**own, **previous})
        try:
            service.start(install)
        except SynedaraError as again:
            raise SynedaraError(f"the Synedara Console did not start with its new settings ({e}) nor with its "
                                f"previous ones ({again}); it is not running. Its previous settings are saved: fix "
                                "the cause, run `synedara console start`, then apply the new Console settings again "
                                "with `synedara configure`")
        install.save_state(pending={**(install.state().get("pending") or {}), "console_restart": False})
        raise SynedaraError(f"the Synedara Console did not start with its new settings ({e}); the previous Console "
                            f"settings are back and it runs at {service.address(install)}")
    info(f"  Synedara Console restarted at {service.address(install)}")


MCP_EDGE_SECONDS = 120


def check_mcp_edge(settings, seconds=MCP_EDGE_SECONDS):
    """Through the public listener, as the proxy reaches it: /mcp without a token must answer 401 with the OAuth
    resource metadata (the edge has loaded the realm's keys). Retried while the edge starts."""
    bind = settings["SYNEDARA_PUBLIC_BIND"]
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind, bind)
    deadline, seen = time.monotonic() + seconds, "no answer"
    while True:
        try:
            connection = http.client.HTTPConnection(host, int(settings["SYNEDARA_PUBLIC_PORT"]), timeout=5)
            try:
                connection.request("GET", "/mcp", headers={"Host": settings["SYNEDARA_MCP_HOSTNAME"]})
                response = connection.getresponse()
                challenge = response.getheader("WWW-Authenticate") or ""
                if response.status == 401 and "resource_metadata" in challenge:
                    info("  MCP edge: /mcp asks for a token with the sign-in metadata (checked through the public "
                         "listener)")
                    return
                seen = f"HTTP {response.status}" + (f", {challenge}" if challenge else ", no WWW-Authenticate")
            finally:
                connection.close()
        except (OSError, http.client.HTTPException) as e:
            seen = str(e)
        if time.monotonic() >= deadline:
            raise SynedaraError(f"the MCP edge does not ask for a token at {host}:{settings['SYNEDARA_PUBLIC_PORT']}"
                                f"/mcp (last: {seen}); see `docker logs synedara-mcp`, then run configure again")
        time.sleep(2)


def restart_mcp(install, stack, settings):
    """Its config and token are single-file bind mounts, replaced by a rename: only a restart mounts the new files
    (a new default bank, a rotated token). Owed until it has succeeded (state pending.mcp_restart)."""
    stack.compose(settings, "restart", "mcp")
    pending = install.state().get("pending") or {}
    install.save_state(pending={**pending, "mcp_restart": False})
    info("  MCP edge restarted with its new configuration")


def mcp_files(install):
    """The MCP edge's mounted files as they are now (to see whether a render changed them)."""
    return {name: (install.rendered / name).read_bytes() if (install.rendered / name).exists() else None
            for name in ("agentgateway.yaml", "mcp-token")}


def prune_set(args, banks):
    """--remove-unlisted-items: banks whose live items the file does not name are removed (listed banks only)."""
    named = set(getattr(args, "remove_unlisted_items", None) or [])
    if getattr(args, "leave_bank_diff", False) and (named or getattr(args, "accept_bank_diff", False)):
        raise SynedaraError("--leave-bank-diff leaves the differences; --accept-bank-diff and --remove-unlisted-items "
                            "apply them: not both", code=2)
    unknown = named - {b["id"] for b in banks}
    if unknown:
        raise SynedaraError(f"--remove-unlisted-items: not on the list: {', '.join(sorted(unknown))}")
    return named


def engine_settings_after(install, engine, unset_engine):
    """engine.env as configure leaves it: what the banks file's webhook check runs against."""
    return {k: v for k, v in {**read_env(install.engine_env_file), **engine}.items() if k not in unset_engine}


def pending_rotations(install, settings, before_secrets, secrets):
    """Secrets that must reach the live system: changed now, or left from a configure that failed after saving."""
    pending = install.state().get("pending") or {}
    webhook = set(pending.get("webhook_secrets") or []) | set(rotated_webhook_secrets(before_secrets, secrets))
    return {"webhook_secrets": sorted(k for k in webhook if secrets.get(k)),
            "oauth_password": settings["SYNEDARA_ACCESS"] == "online" and bool(
                pending.get("oauth_password") or oauth_password_changed(before_secrets, secrets)),
            # the MCP edge's new files are mounted by a restart, still owed after a failed run
            "mcp_restart": settings["SYNEDARA_ACCESS"] == "online" and bool(pending.get("mcp_restart")),
            # the Console reads its own settings at start: a restart still owed after a failed run
            "console_restart": bool(pending.get("console_restart"))}


def schedule_needs_rewrite(install, runner, settings):
    """The schedule is installed and the crontab's lines are not the ones these settings give."""
    if not install.state().get("schedule"):
        return False
    return schedule.installed(install, runner) != schedule.lines(install, settings)


def oauth_password_changed(before, after):
    return bool(after.get("SYNEDARA_MCP_OAUTH_USER_PASSWORD")) and \
        before.get("SYNEDARA_MCP_OAUTH_USER_PASSWORD") != after.get("SYNEDARA_MCP_OAUTH_USER_PASSWORD")


def rotated_webhook_secrets(before, after):
    """Webhook signing secrets that existed and now have another value."""
    return sorted(k for k in after if k.startswith(bankfile.WEBHOOK_SECRET_PREFIX) and before.get(k)
                  and before[k] != after[k])


def preview_configure(install, runner, before, settings, before_banks, banks, before_secrets, secrets, engine,
                      llm_values, unset_engine, unset_llm, logins, operator_text, rotations, rewrite_schedule,
                      new_ids, prune=(), leave=False):
    """`configure --preview`: every validation of configure, then what applying would change. Writes nothing
    and starts nothing; the banks dry-run needs the running engine."""
    running = Api.for_install(install, before, before_secrets)
    try:
        running.health()
    except SynedaraError as e:
        raise SynedaraError(f"the engine is not running ({e}); a preview needs it for the banks dry-run: start it "
                            "with `synedara up`")
    check_new_listeners(before, settings, runner)
    engine_now, llm_now = read_env(install.engine_env_file), read_env(install.llm_env_file)
    schema = bankfile.validate_remote(running, banks, settings, secrets,
                                      engine_settings_after(install, engine, unset_engine))
    aliases = alias_collisions(running, new_ids)
    if aliases:
        raise SynedaraError("these new bank ids are already aliases of other banks: " + ", ".join(aliases))
    llm_after = {k: v for k, v in {**llm_now, **llm_values}.items() if k not in unset_llm}
    Stack(install, runner).check_render(
        settings, llm_env=install.llm_env_file.exists() or bool(llm_after) or bool(logins),
        codex_keys=sorted(set(install.state().get("codex_logins", [])) | {k for k, _ in logins}))
    lines = [f"{k}: {before.get(k, '')} -> {settings.get(k, '')}" for k in sorted(set(before) | set(settings))
             if k.startswith("SYNEDARA_") and before.get(k, "") != settings.get(k, "")]
    lines += [f"secret {k}: {'changed' if k in before_secrets else 'added'}" for k in sorted(secrets)
              if before_secrets.get(k) != secrets[k]]
    for what, now, given, unset in (("engine setting", engine_now, engine, unset_engine),
                                    ("LLM setting", llm_now, llm_values, unset_llm)):
        for key in sorted(set(given) | set(unset)):
            shown = (lambda v: "value hidden") if what == "LLM setting" or SECRET_NAME.search(key) else \
                (lambda v: "value hidden" if "@" in v or "?" in v else v)
            if key in unset:
                lines.append(f"{what} {key}: removed")
            elif key not in now:
                lines.append(f"{what} {key}: added ({shown(given[key])})")
            elif now[key] != given[key]:
                lines.append(f"{what} {key}: changed ({shown(now[key])} -> {shown(given[key])})")
    lines += [f"Codex login {k or 'primary'}: imported" for k, _ in logins]
    old_ids, new_ids = [b["id"] for b in before_banks], [b["id"] for b in banks]
    lines += [f"bank {i}: added to the list" for i in new_ids if i not in old_ids]
    lines += [f"bank {i}: removed from the list (its data is kept)" for i in old_ids if i not in new_ids]
    for bank in banks:
        item = bankfile.plan_live(running, bank, schema, prune=bank["id"] in prune)
        lines += [f"{line} (left as it is)" for line in item.lines] if leave and item.exists else item.lines
    for key in rotations["webhook_secrets"]:
        hooks = sum(1 for b in banks for h in b.get("webhooks") or [] if h.get("secret_key") == key)
        lines.append(f"webhook signing secret {key}: rotated on {hooks} webhook(s)")
    if operator_text is not None:
        current = install.instructions_file.read_text() if install.instructions_file.exists() else ""
        if current != operator_text + ("\n" if operator_text else ""):
            lines.append("agent instructions: " + ("changed" if operator_text else "cleared"))
    if rotations["oauth_password"]:
        lines.append("MCP OAuth user password: set in the realm")
    if rewrite_schedule:
        lines.append("schedule (guard, check, LLM watch): rewritten")
    info("Preview of `synedara configure`:")
    for line in lines or ["no changes"]:
        info(f"  {line}")
        record_preview(line)
    info("Preview only: nothing was changed.")
    return 0


def pending_engine_change(install, stack, settings):
    """(image to keep, target) when the configured engine image differs from the current one.
    Only `upgrade` moves the engine to a new image; `configure` and `up` keep the current one
    (running, or recorded when stopped)."""
    current = (stack.inspect(ENGINE) or {}).get("Config", {}).get("Image") or install.state().get("engine_image")
    target = settings.get("SYNEDARA_ENGINE_IMAGE_OVERRIDE") or settings["SYNEDARA_ENGINE_IMAGE_PIN"]
    return (current if current and current != target else None), target


def alias_collisions(api, new_ids):
    if not new_ids:
        return []
    hits = []
    for bank in api.list_banks():
        if bank.get("bank_id") in new_ids:
            continue
        for alias in (bank.get("matched_aliases") or []) + ([bank["display_alias"]] if bank.get("display_alias") else []):
            if alias in new_ids:
                hits.append(alias)
    return sorted(set(hits))


def cmd_up(install, runner, args):
    settings = install.settings()
    stack = Stack(install, runner)
    stack.render(settings, install.secrets())
    keep, target = pending_engine_change(install, stack, settings)
    stack.compose(settings, "up", "-d", "--remove-orphans", engine_image=keep)
    if settings["SYNEDARA_ACCESS"] == "online" and (install.state().get("pending") or {}).get("mcp_restart"):
        restart_mcp(install, stack, settings)
    stack.wait_serving()
    if keep:
        info(f"The engine keeps running {keep}. Run `synedara upgrade` to move it to {target} safely.")
    info("Up.")
    return 0


def cmd_down(install, runner, args):
    Stack(install, runner).compose(install.settings(), "stop")
    info("Stopped (containers kept; `synedara up` starts them again).")
    return 0


def cmd_status(install, runner, args):
    settings = install.settings()
    if not banks_set(settings):  # no stack can run yet: the next step, not Compose's error
        info(f"Synedara {(REPO / 'VERSION').read_text().strip()} — runtime={install.runtime}")
        info(f"  {setup_missing(install)}")
        return 1
    stack = Stack(install, runner)
    ps = stack.compose(settings, "ps", "--all", "--format", "json").stdout
    rows = [json.loads(line) for line in ps.splitlines() if line.strip()]
    info(f"Synedara {(REPO / 'VERSION').read_text().strip()} — ai={settings['SYNEDARA_AI']} "
         f"access={settings['SYNEDARA_ACCESS']} runtime={install.runtime}")
    for row in rows:
        info(f"  {row.get('Name', '?'):22} {row.get('State', '?'):10} {row.get('Health', '') or ''}")
    if settings["SYNEDARA_AI"] == "on" or (install.runtime / "alerts.json").exists():
        for text in alerts.status_lines(install):  # the LLM watch (guide Phase 8), also with the stack down
            info(text)
    if not rows:
        info("  no containers")
        return 1
    try:
        api = Api.for_install(install, settings)
        info(f"  engine {api.version().get('api_version', '?')}; banks: "
             + ", ".join(sorted(b["bank_id"] for b in api.list_banks())))
    except SynedaraError as e:
        warn(f"engine not reachable: {e}")
        return 1
    try:
        registry = clients.load(install)
    except SynedaraError as e:
        warn(f"client registry: {e}")
        return 1
    try:
        registry = clients.refresh(install, runner)
    except SynedaraError as e:
        warn(f"client machines shown as recorded: {e}")
    info(f"Client machines ({len(registry)}):" if registry else "Client machines: none enrolled")
    for key, entry in sorted(registry.items()):
        info(f"  {key:24} {','.join(entry.get('agents') or []) or '?':24} plugin {clients.version_of(entry) or '?':8} "
             f"last seen {entry.get('last_seen') or 'never'} ({entry.get('peer')})"
             + ("" if clients.confirmed(entry) else " - enrolled, not confirmed"))
    return 0


def cmd_uninstall(install, runner, args):
    if not install.exists():
        raise SynedaraError(f"no install at {install.runtime}")
    settings = install.settings()
    # Compose cannot run without banks: a bare install never started a stack, any other one is refused first.
    stack_set_up = banks_set(settings)
    if not stack_set_up and not install.state().get("bare"):
        raise SynedaraError(setup_missing(install))
    if not confirm(f"Stop and remove the Synedara containers and network ({install.runtime} keeps its data)?",
                   args.yes, key="uninstall"):
        raise SynedaraError("not confirmed", code=2)
    stack = Stack(install, runner)
    down = ["down", "--remove-orphans"]
    if args.purge:
        if not confirm("PURGE: also delete the data volumes and the runtime directory? This cannot be undone.",
                       args.yes and args.purge_confirmed, key="purge"):
            raise SynedaraError("purge not confirmed (non-interactive purge needs --yes --purge --i-know)", code=2)
        down.append("--volumes")
    schedule.remove(install, runner)
    from synedara_console import service
    service.disable(install, runner)
    service.stop(install)
    if stack_set_up:
        stack.compose(settings, *down)
    removed = "containers, network, volumes, schedules" if stack_set_up else "the schedules (no stack was set up)"
    if args.purge:
        shutil.rmtree(install.runtime)
        info(f"Removed {removed} and the runtime directory.")
    elif stack_set_up:
        info("Removed containers, network and schedules. Volumes and the runtime directory are kept.")
    else:
        info("Removed the schedules (no stack was set up). The runtime directory is kept.")
    return 0
