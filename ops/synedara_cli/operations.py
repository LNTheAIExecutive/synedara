"""check, guard, backup, restore, snapshot, upgrade."""
import json
import os
import re
import sys
import tempfile
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path

from . import alerts, banks as bankfile, clients
from .api import Api
from .settings import REPO, local_api_url
from .stack import AUTH, EMBEDDINGS, ENGINE, Stack
from .util import (SynedaraError, ask, confirm, info, interactive, record_change, record_confirmation, record_finding,
                   record_file, record_preview, session, warn, write_text_atomic)

UPSTREAM = "https://github.com/vectorize-io/hindsight"
SNAPSHOT = REPO / "ops" / "snapshot.py"
ENGINE_DATA = "/home/hindsight/.pg0"
AUTH_DATA = "/opt/keycloak/data"
# docker cp of engine or sign-in data: as long as the largest volume may take on a slow disk.
DATA_COPY_TIMEOUT = 7200


def now_stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def new_dir(parent, name):
    """parent/name, or parent/name-2, -3, ... when two runs fall in the same second."""
    parent.mkdir(parents=True, exist_ok=True)
    for n in range(1, 1000):
        candidate = parent / (name if n == 1 else f"{name}-{n}")
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        os.chmod(candidate, 0o700)
        return candidate
    raise SynedaraError(f"cannot create a new directory under {parent}")


# --- check -------------------------------------------------------------------------------

class Findings:
    def __init__(self):
        self.items = []
        self.differences = []  # [{line, accepted}]: each bank difference as reported, for the Console
        if session():
            session().finding_sources.append(self)  # structured result of a run from code (core.run)

    def fail(self, message):
        self.items.append(("FAIL", message))

    def note(self, message):
        self.items.append(("INFO", message))

    def warn(self, message):
        self.items.append(("WARNING", message))

    def ok(self, message):
        self.items.append(("OK", message))

    @property
    def failed(self):
        return any(level == "FAIL" for level, _ in self.items)

    def print(self):
        for level, message in self.items:
            print(f"{level:7} {message}", flush=True)


def plugin_version():
    package = REPO / "hindsight" / "hindsight-integrations" / "coding-agents" / "package.json"
    return json.loads(package.read_text())["version"]


def release_tuple(tag):
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", tag)
    return tuple(int(x) for x in match.groups()) if match else None


def weights_digest(stack, model):
    result = stack.exec(EMBEDDINGS, ["ollama", "show", "--modelfile", model], check=False, timeout=60)
    found = re.search(r"^FROM .*/blobs/sha256-([0-9a-f]{64})$", result.stdout or "", re.MULTILINE)
    return f"sha256:{found.group(1)}" if found else None


def cmd_check(install, runner, args):
    settings = install.settings()
    stack = Stack(install, runner)
    f = Findings()
    git = lambda *a, **kw: runner.run(["git", "-C", str(REPO), *a], check=False, **kw)

    status = git("status", "--porcelain")
    if status.returncode != 0:
        f.fail(f"cannot read the checkout state: {(status.stderr or '').strip()}")
    elif status.stdout.strip():
        f.fail("local edits in the checkout:\n        " + "\n        ".join(status.stdout.strip().splitlines()))
    else:
        f.ok("checkout has no local edits")
    sub = git("submodule", "status", "hindsight")
    if sub.stdout[:1] in ("+", "-", "U"):
        f.fail(f"hindsight/ submodule is not at the pinned commit: {sub.stdout.strip()}")

    fetched = git("fetch", "--quiet", timeout=60)
    behind = git("rev-list", "--count", "HEAD..@{upstream}") if fetched.returncode == 0 else None
    if behind is None or behind.returncode != 0:
        f.note("checkout vs its upstream branch: unknown (offline or no upstream)")
    elif behind.stdout.strip() != "0":
        f.note(f"checkout is {behind.stdout.strip()} commit(s) behind its upstream branch (update available)")

    expected = {s: c for s, c in stack.config(settings)["services"].items()}
    hashes = stack.config_hashes(settings)
    for service, cfg in expected.items():
        name = cfg["container_name"]
        data = stack.inspect(name)
        if not data:
            f.fail(f"{name} is not running")
            continue
        labels = data.get("Config", {}).get("Labels", {}) or {}
        if labels.get("com.docker.compose.config-hash") != hashes.get(service):
            f.fail(f"{name} differs from the rendered compose (run `synedara up` to apply)")
        if data.get("Config", {}).get("Image") != cfg["image"]:
            f.fail(f"{name} runs {data.get('Config', {}).get('Image')}, expected {cfg['image']}")
            continue
        repo, _, digest = cfg["image"].partition("@")
        digests = runner.run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", data["Image"]],
                             check=False).stdout or "[]"
        if digest and not any(d.endswith("@" + digest) for d in json.loads(digests)):
            f.fail(f"{name}: image content does not match the pinned digest {digest}")
        else:
            f.ok(f"{name}: running the pinned image")

    override = settings.get("SYNEDARA_ENGINE_IMAGE_OVERRIDE")
    if override:
        f.note(f"engine image override in use: {override} (release match skipped)")
    else:
        release = settings["SYNEDARA_ENGINE_RELEASE"]
        sub = ["git", "-C", str(REPO / "hindsight")]
        tag = runner.run([*sub, "describe", "--tags", "--exact-match"], check=False)
        if tag.returncode != 0:
            # A shallow submodule clone carries no tags: fetch the pinned one, then ask again.
            runner.run([*sub, "fetch", "--quiet", "--depth", "1", "origin", "tag", release], check=False, timeout=120)
            tag = runner.run([*sub, "describe", "--tags", "--exact-match"], check=False)
        commit = runner.run(["git", "-C", str(REPO / "hindsight"), "rev-parse", "HEAD"], check=False).stdout.strip()
        engine = stack.inspect(ENGINE)
        labels = (engine or {}).get("Config", {}).get("Labels", {}) or {}
        if tag.returncode != 0:
            f.fail(f"hindsight/ submodule at {commit[:12]} carries no tag and {release} could not be fetched "
                   f"(offline?); run `git -C hindsight fetch origin tag {release}`")
        elif tag.stdout.strip() != release:
            f.fail(f"hindsight/ submodule is at {tag.stdout.strip()}, images.env names {release}")
        elif engine and (labels.get("org.opencontainers.image.version") != release.lstrip("v")
                         or labels.get("org.opencontainers.image.revision") != commit):
            f.fail(f"engine image labels (version {labels.get('org.opencontainers.image.version')}, revision "
                   f"{labels.get('org.opencontainers.image.revision', '')[:12]}) do not belong to {release} ({commit[:12]})")
        elif engine:
            f.ok(f"submodule and engine image both name {release}")

    pin = settings["SYNEDARA_EMBEDDINGS_MODEL_DIGEST"]
    seen = weights_digest(stack, settings["SYNEDARA_EMBEDDINGS_MODEL"]) if stack.inspect(EMBEDDINGS) else None
    if seen is None:
        f.fail("cannot read the embedding model's weights digest")
    elif seen != pin:
        f.fail(f"embedding model weights {seen} differ from the pin {pin}")
    else:
        f.ok("embedding model weights match the pin")

    tags = runner.run(["git", "ls-remote", "--tags", UPSTREAM, "refs/tags/v*"], check=False, timeout=60)
    if tags.returncode != 0:
        f.note("newer upstream release: unknown (offline)")
    else:
        releases = sorted(filter(None, (release_tuple(line.split("refs/tags/")[-1])
                                        for line in tags.stdout.splitlines() if not line.endswith("^{}"))))
        pinned = release_tuple(settings["SYNEDARA_ENGINE_RELEASE"])
        if releases and pinned and releases[-1] > pinned:
            f.note(f"newer upstream release available: v{'.'.join(map(str, releases[-1]))} "
                   f"(pinned {settings['SYNEDARA_ENGINE_RELEASE']})")

    try:
        api = Api.for_install(install, settings)
        for bank in install.banks():
            stats = api.bank_stats(bank["id"])
            failed, pending = stats.get("failed_operations", 0), stats.get("pending_operations", 0)
            if failed or pending:
                f.note(f"bank {bank['id']}: {failed} failed, {pending} pending operations")
        check_bank_drift(install, api, f, getattr(args, "accept_diff", None))
    except SynedaraError as e:
        f.fail(f"engine API: {e}")
    check_clients(install, runner, f)
    if settings["SYNEDARA_AI"] == "on":
        record_provider_results(f, provider_results(install, runner, settings))
    for level, message in alerts.findings(install, settings):  # the LLM watch (guide Phase 8)
        {"FAIL": f.fail, "WARNING": f.warn}[level](message)
    if install.runtime.exists():  # the last result, for the Console (guide 7.5, 7.10)
        write_text_atomic(install.runtime / "last-check.json", json.dumps(
            {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "failed": f.failed,
             "findings": [{"level": level, "message": message} for level, message in f.items],
             "differences": f.differences}) + "\n", 0o600)
    f.print()
    return 1 if f.failed else 0


def record_provider_results(f, results):
    """An exhausted quota is a warning (guide 6.4), neither a failure nor mere information."""
    for level, message in results:
        {"FAIL": f.fail, "WARNING": f.warn, "OK": f.ok}[level](message)


def check_clients(install, runner, f):
    """Client machines on another plugin version than this server's: information, like an update (6.6)."""
    pinned = plugin_version()
    try:
        registry = clients.load(install)
    except SynedaraError as e:
        f.fail(f"client registry: {e}")
        return
    try:
        registry = clients.refresh(install, runner)
    except SynedaraError as e:
        f.warn(f"client machines: last seen and running versions not read: {e}")
    for key, entry in sorted(registry.items()):
        running = clients.version_of(entry)
        if running != pinned:
            shown = f"plugin {running}" if running else "an unknown plugin version"
            f.note(f"client {key} runs {shown}, this server needs {pinned} (update it with "
                   "`synedara-client update` on that machine)")


def check_bank_drift(install, api, f, accept_file=None):
    """The banks file against the live banks (guide 6.1). After an upgrade the export may change
    shape; differences are then accepted line by line, as `upgrade --accept-diff` (§10.2)."""
    lines, unmanaged = bankfile.drift(api, install.banks())
    accepted_file = install.accepted_bank_diff_file
    if accept_file:
        wanted = [line.strip() for line in Path(accept_file).read_text().splitlines() if line.strip()]
        unknown = [line for line in wanted if line not in lines]
        if unknown:  # nothing is accepted; the differences as they are now are still reported
            f.fail("--accept-diff names differences check does not report (nothing accepted):\n  "
                   + "\n  ".join(unknown))
        else:
            write_text_atomic(accepted_file, "".join(line + "\n" for line in wanted), 0o600)
    accepted = set(accepted_file.read_text().splitlines()) if accepted_file.exists() else set()
    f.differences = [{"line": line, "accepted": line in accepted} for line in lines]
    for line in lines:
        if line in accepted:
            f.note(f"{line} (accepted)")
        else:
            f.fail(f"{line} (apply with `synedara configure`, or capture with `synedara bank export`)")
    for line in unmanaged:
        f.note(line)
    if not lines:
        f.ok("live banks match the banks file")


def cmd_bank(install, runner, args):
    if args.action == "export":
        token = os.environ.get("SYNEDARA_API_TOKEN")
        if not install.exists() and not (args.url and token):
            raise SynedaraError(f"no install at {install.runtime}; to export from another instance give --url and "
                                "its token in SYNEDARA_API_TOKEN")
        if args.url:
            api = Api(args.url, token or install.secrets()["SYNEDARA_TENANT_API_KEY"])
        else:
            api = Api.for_install(install, install.settings(), {**install.secrets(), **(
                {"SYNEDARA_TENANT_API_KEY": token} if token else {})})
        if args.masked and not args.out:
            raise SynedaraError("--masked goes with --out (stdout is always masked)")
        entries = [bankfile.export_entry(api, bank_id, redact=not args.out or args.masked) for bank_id in args.bank_ids]
        text = json.dumps(entries, indent=2, ensure_ascii=False) + "\n"
        if args.out:
            write_text_atomic(Path(args.out), text, 0o600)
            record_file("banks-entry-masked" if args.masked else "banks-entry", args.out)
            info(f"Wrote {len(entries)} bank(s) to {args.out}" + (", masked." if args.masked else "."))
        else:
            sys.stdout.write(text)
        if any(e.get("webhooks") for e in entries):
            warn("webhook signing secrets are never returned by the engine: add a secret_key to each webhook that "
                 "needs one" + ("" if args.out and not args.masked else
                                "; webhook URLs, header and parameter values are masked (replace them before "
                                "using the entry, or export with --out)"))
        return 0
    if args.action == "export-data":
        listed_bank(install, args.bank_id)
        info(f"Bank {args.bank_id} written: {export_bank_data(install, runner, args.bank_id, args.out)}")
        return 0
    if args.action == "import-data":
        return import_bank_data(install, runner, args)
    if args.action == "repair":
        listed_bank(install, args.bank_id)
        result = Stack(install, runner).exec(
            ENGINE, ["hindsight-admin", "repair-bank", "--bank", args.bank_id, *(["--dry-run"] if args.dry_run else [])],
            check=False, timeout=7200)
        for text in (result.stdout, result.stderr):  # the totals, then the names of failed indexes
            if (text or "").strip():
                print(text.rstrip(), flush=True)
        if result.returncode != 0:
            raise SynedaraError(f"repair-bank reported failures for {args.bank_id} (exit {result.returncode}); see "
                                "the lines above, and run it again")
        return 0
    if args.action == "delete":
        return delete_bank(install, runner, args)
    if args.action == "adopt":
        return adopt_bank(install, args.bank_id)
    if args.action == "remove":
        return remove_bank_items(install, runner, args)
    raise SynedaraError(f"unknown bank action {args.action}")


def adopt_bank(install, bank_id):
    """The live bank (as changed in the admin UI) written into its banks entry, so `check` finds no drift: its
    name (when it is not the id), manifest and webhooks. The entry keeps its purpose, page trigger and each
    webhook's secret_key (the engine never returns a secret)."""
    listed_bank(install, bank_id)
    banks = install.banks()
    entry = next(b for b in banks if b["id"] == bank_id)
    live = bankfile.export_entry(Api.for_install(install), bank_id, redact=False)
    keys = {h["url"]: h["secret_key"] for h in entry.get("webhooks") or [] if h.get("secret_key")}
    adopted = {"id": bank_id, **{k: live[k] for k in ("name",) if k in live},
               **{k: entry[k] for k in ("purpose", "page_trigger") if k in entry}, "template": live["template"]}
    hooks = [{**h, **({"secret_key": keys[h["url"]]} if h["url"] in keys else {})} for h in live.get("webhooks", [])]
    if hooks:
        adopted["webhooks"] = hooks
    banks[banks.index(entry)] = adopted
    install.save_banks(banks)
    install.accepted_bank_diff_file.unlink(missing_ok=True)
    record_change(f"bank {bank_id}: live configuration written into the banks file")
    info(f"Bank {bank_id}: the banks file now holds its live configuration.")
    return 0


def delete_bank(install, runner, args):
    """A bank with all its data (owner decision 2026-10-30, guide 7.1): confirmed, the bank id typed, a data
    export first; then off the list (so nothing can write it again), then deleted in the engine. A bank already
    off the list but still in the engine (removed earlier, or a delete that stopped half way) is deleted too."""
    bank_id = args.bank_id
    settings = install.settings()
    listed = bank_id in {b["id"] for b in install.banks()}
    if not listed and Api.for_install(install, settings).export_bank(bank_id) is None:
        raise SynedaraError(f"bank {bank_id!r} is not on the list and not in the engine")
    if listed and len(install.banks()) == 1:
        raise SynedaraError(f"bank {bank_id} is the last bank on the list, and an empty list would let every bank be "
                            "written; add another bank first")
    if listed and settings["SYNEDARA_ACCESS"] == "online" and settings.get("SYNEDARA_MCP_DEFAULT_BANK") == bank_id:
        raise SynedaraError(f"bank {bank_id} is SYNEDARA_MCP_DEFAULT_BANK, the default bank for web assistants; choose "
                            "another one first with `synedara configure --set SYNEDARA_MCP_DEFAULT_BANK=<bank>`")
    plan = (f"bank {bank_id}: " + ("removed from the list, then " if listed else "")
            + "deleted with all its data (a data export is taken first)")
    info(plan)
    record_preview(plan)
    if args.preview:
        info("Preview only: nothing was changed.")
        return 0
    if not confirm(f"Delete bank {bank_id} and ALL its memories? A data export is taken first.", args.yes,
                   key="bank-delete"):
        raise SynedaraError("not confirmed", code=2)
    typed = args.confirm_id
    if typed is None and interactive():
        typed = ask(f"Type the bank id ({bank_id}) to confirm")
    if typed is None:
        record_confirmation("bank-delete-id", f"Type the bank id ({bank_id}) to confirm (option confirm_id)", False)
        raise SynedaraError(f"deleting a bank needs its id typed to confirm: add --confirm-id {bank_id}", code=2)
    if typed != bank_id:
        raise SynedaraError(f"the typed bank id {typed!r} does not match {bank_id!r}; nothing was deleted", code=2)
    archive = export_bank_data(install, runner, bank_id)
    info(f"  data export: {archive}")
    if listed:
        from . import lifecycle
        try:
            lifecycle.unlist_bank(install, runner, bank_id)
        except SynedaraError as e:
            unlisted = bank_id not in {b["id"] for b in install.banks()}
            raise SynedaraError(f"bank {bank_id}: taking it off the list failed: {e}. Its data export is {archive}. "
                                + ("The banks file no longer lists it; once `synedara up` succeeds, run `synedara bank "
                                   f"delete {bank_id}` again to finish" if unlisted else "Nothing was deleted"))
    try:
        Api.for_install(install).delete_bank(bank_id)
    except SynedaraError as e:
        raise SynedaraError(f"bank {bank_id} is off the list (its data export is {archive}), but deleting it in the "
                            f"engine failed: {e}. Run `synedara bank delete {bank_id}` again to finish")
    record_change(f"bank {bank_id}: deleted")
    info(f"Bank {bank_id} deleted. Its data export is {archive}.")
    return 0


def remove_bank_items(install, runner, args):
    """Mental models, directives and webhooks of a listed bank removed from the banks file and live, so `check`
    finds no drift afterwards. The file is saved only when every live delete has succeeded."""
    bank_id = args.bank_id
    listed_bank(install, bank_id)
    wanted = list(dict.fromkeys([("mental model", m) for m in args.mental_model or []]
                                + [("directive", d) for d in args.directive or []]
                                + [("webhook", w) for w in args.webhook or []]))
    if not wanted:
        raise SynedaraError("name at least one --mental-model, --directive or --webhook")
    banks = install.banks()
    entry = next(b for b in banks if b["id"] == bank_id)
    template = entry.get("template") or {}
    api = Api.for_install(install)
    live = api.export_bank(bank_id) or {}
    live_models = {m["id"] for m in live.get("mental_models") or []}
    live_directives, live_hooks = {}, {}
    for item in api.list_directives(bank_id):
        live_directives.setdefault(item["name"], []).append(item["id"])
    for hook in api.list_webhooks(bank_id):
        live_hooks.setdefault(hook["url"], []).append(hook["id"])
    in_file = {"mental model": {m.get("id") for m in template.get("mental_models") or []},
               "directive": {d.get("name") for d in template.get("directives") or []},
               "webhook": {h.get("url") for h in entry.get("webhooks") or []}}
    live_ids = {"mental model": {m: [m] for m in live_models}, "directive": live_directives, "webhook": live_hooks}
    plan, problems = [], []
    for kind, name in wanted:
        ids = live_ids[kind].get(name, [])
        label = f"{kind} {bankfile.shown_url(name) if kind == 'webhook' else repr(name)}"
        if name not in in_file[kind] and not ids:
            problems.append(f"bank {bank_id}: {label} is neither in the banks file nor live")
        if len(ids) > 1:
            problems.append(f"bank {bank_id}: {len(ids)} live items match {label}; remove the duplicates in the admin "
                            "UI first")
        plan.append((kind, name, ids, label))
    if problems:
        raise SynedaraError("\n  - ".join(["nothing was removed:"] + problems))
    for kind, name, ids, label in plan:
        where = " and ".join(w for w, present in (("the banks file", name in in_file[kind]), ("live", bool(ids)))
                             if present)
        line = f"bank {bank_id}: {label.replace('mental model', 'mental_model')}: removed (from {where})"
        info(f"  {line}")
        record_preview(line)
    if args.preview:
        info("Preview only: nothing was changed.")
        return 0
    if not confirm(f"Remove these from bank {bank_id}?", args.yes, key="bank-remove"):
        raise SynedaraError("not confirmed", code=2)
    delete = {"mental model": api.delete_mental_model, "directive": api.delete_directive,
              "webhook": api.delete_webhook}
    done = []
    for kind, name, ids, label in plan:
        for item_id in ids:
            try:
                delete[kind](bank_id, item_id)
            except SynedaraError as e:
                raise SynedaraError(f"bank {bank_id}: removing {label} failed: {e}. The banks file is unchanged"
                                    + (f"; already removed live: {', '.join(done)}" if done else ""))
        done.append(label)
    removed = {kind: {name for k, name, _, _ in plan if k == kind} for kind in in_file}
    if template:
        for key, kind, field in (("mental_models", "mental model", "id"), ("directives", "directive", "name")):
            kept = [i for i in template.get(key) or [] if i.get(field) not in removed[kind]]
            if kept:
                template[key] = kept
            else:
                template.pop(key, None)
        entry["template"] = template
    hooks = [h for h in entry.get("webhooks") or [] if h.get("url") not in removed["webhook"]]
    if hooks:
        entry["webhooks"] = hooks
    else:
        entry.pop("webhooks", None)
    install.save_banks(banks)
    for label in done:
        record_change(f"bank {bank_id}: {label} removed")
    info("Removed.")
    return 0


# --- per-bank data (hindsight-admin export-bank, import-bank, repair-bank; admin/cli.py:1355, 1418, 825) ----

def bank_archive():
    """A path in the engine container of its own per run: export-data takes no lock and may run beside a delete
    or an import."""
    return f"/tmp/synedara-bank-{uuid.uuid4().hex}.zip"


def listed_bank(install, bank_id):
    if bank_id not in {b["id"] for b in install.banks()}:
        raise SynedaraError(f"bank {bank_id!r} is not on the list; add it first with `synedara configure --bank {bank_id}`")


def export_bank_data(install, runner, bank_id, out=None):
    """The whole bank as upstream's portable archive (documents, facts, configuration; no embeddings)."""
    stack = Stack(install, runner)
    target = Path(out) if out else new_dir(install.runtime / "backups", f"bank-{bank_id}-{now_stamp()}") / f"{bank_id}.zip"
    path = bank_archive()
    try:
        stack.exec(ENGINE, ["hindsight-admin", "export-bank", "--bank", bank_id, "--output", path], timeout=7200)
        runner.run(["docker", "cp", f"{ENGINE}:{path}", str(target)], timeout=DATA_COPY_TIMEOUT)
    finally:
        stack.exec(ENGINE, ["rm", "-f", path], check=False)
    os.chmod(target, 0o600)
    record_file("bank-archive", target)
    return target


def copy_into_engine(runner, source, path):
    """docker cp creates the file as root; hand it to the engine user, who reads it."""
    runner.run(["docker", "cp", str(source), f"{ENGINE}:{path}"], timeout=DATA_COPY_TIMEOUT)
    runner.run(["docker", "exec", "--user", "0", ENGINE, "chown", "1000:1000", path])


def import_bank_data(install, runner, args):
    """Restore one bank from an export-bank archive, with restore's rules: confirmation or --yes, and the
    bank saved first. Upstream imports a whole bank and never into an existing one (admin/cli.py:1431-1436),
    so a listed bank that exists must still be empty; it is saved, then replaced."""
    bank_id, archive = args.bank_id, Path(args.archive)
    listed_bank(install, bank_id)
    if not archive.is_file():
        raise SynedaraError(f"{archive}: no such archive (an export-bank .zip)")
    settings = install.settings()
    api = Api.for_install(install, settings)
    exists = api.export_bank(bank_id) is not None
    if exists:
        stats = api.bank_stats(bank_id)
        if stats.get("total_documents") or stats.get("total_nodes"):
            raise SynedaraError(f"bank {bank_id} already holds data, and the engine imports a whole bank, never into "
                                "one with data. Import under another listed bank id, or save it with `synedara bank "
                                "export-data` and delete it in the admin UI first")
    question = f"Import {archive} as bank {bank_id}?"
    if exists:
        question += " The existing empty bank is replaced (it is saved first)."
    if not confirm(question, args.yes, key="import-data"):
        raise SynedaraError("not confirmed", code=2)
    stack = Stack(install, runner)
    if exists:
        info(f"Bank {bank_id} saved first: {export_bank_data(install, runner, bank_id)}")
        api.delete_bank(bank_id)
    path = bank_archive()
    try:
        copy_into_engine(runner, archive, path)
        # import-bank starts a second engine in the container (admin/cli.py:1541 at v1.3.0); importing ranks nothing,
        # so it loads no reranker model: loading it beside the running server sometimes never returned.
        result = stack.exec(ENGINE, ["hindsight-admin", "import-bank", "--archive", path, "--target-bank", bank_id],
                            env={"HINDSIGHT_API_RERANKER_PROVIDER": "rrf"}, timeout=7200)
    finally:
        stack.exec(ENGINE, ["rm", "-f", path], check=False)
    lines = (result.stdout or "").strip().splitlines()
    info(lines[-1] if lines else f"Imported bank {bank_id}.")
    info("The archive brings its own bank configuration: `synedara check` shows where it differs from the banks "
         "file, and `synedara configure` applies the file.")
    return 0


# --- guard -------------------------------------------------------------------------------

def sub_daily(cron):
    """True for a cron that fires more often than once a day (anything but fixed minute and hour)."""
    fields = (cron or "").split()
    if not fields:
        return False
    return len(fields) != 5 or not (fields[0].isdigit() and fields[1].isdigit())


def refreshes_too_often(trigger):
    """True when a page refreshes after consolidation, or on a cron more frequent than daily (a refresh or a
    scheduled full refresh; MentalModelTrigger, api/http.py:3289-3345 at v1.1.0)."""
    if not trigger:
        return False
    return bool(trigger.get("refresh_after_consolidation") or sub_daily(trigger.get("refresh_cron"))
                or sub_daily(trigger.get("full_refresh_cron")))


def staggered_cron(nightly, window_minutes, bank_id, page_id):
    """The page's own minute in the window that starts at the nightly cron's time:
    offset = CRC32 of `<bank_id>/<page_id>` modulo the window (guide 6.4), so a page keeps its time."""
    minute, hour, *days = nightly.split()
    start = int(hour) * 60 + int(minute) + zlib.crc32(f"{bank_id}/{page_id}".encode()) % int(window_minutes)
    return " ".join([str(start % 60), str(start // 60 % 24), *days])


def cmd_guard(install, runner, args):
    """The page-refresh policy and, at ai=on, the providers; the result is also kept in last-guard.json (the
    Console's home page), including a run that stopped on an error."""
    items = []
    try:
        code = guard(install, runner, items)
    except BaseException as e:  # an interrupted run too: the page must not show the run before it
        reason = "interrupted" if isinstance(e, KeyboardInterrupt) else (str(e) or type(e).__name__)
        items.append(("FAIL", f"guard stopped: {reason}"))
        keep_result(install, "last-guard.json", items, failed=True)
        raise
    keep_result(install, "last-guard.json", items, failed=code != 0)
    return code


def keep_result(install, name, items, failed):
    """The last result for the Console; a failure to write it is a warning, never in place of the run's own."""
    if not install.runtime.exists():
        return
    try:
        write_text_atomic(install.runtime / name, json.dumps(
            {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "failed": failed,
             "findings": [{"level": level, "message": message} for level, message in items]}) + "\n", 0o600)
    except OSError as e:
        warn(f"{name} not written: {e}")


def guard(install, runner, items):
    def found(level, message):
        record_finding(level, message)
        items.append((level, message))

    settings = install.settings()
    api = Api.for_install(install, settings)
    nightly, window = settings["SYNEDARA_GUARD_NIGHTLY_CRON"], settings["SYNEDARA_GUARD_RESET_WINDOW_MINUTES"]
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    findings = 0
    for bank in install.banks():
        manual = bank.get("page_trigger", "nightly") == "manual"
        for page in api.list_pages(bank["id"]):
            trigger = page.get("trigger") or {}
            if manual:
                if trigger.get("refresh_after_consolidation") or trigger.get("refresh_cron") \
                        or trigger.get("full_refresh_cron"):
                    api.update_page_trigger(bank["id"], page["id"], {
                        **trigger, "refresh_after_consolidation": False, "refresh_cron": None,
                        "full_refresh_cron": None})
                    message = (f"bank {bank['id']} page {page['id']} ({page.get('name')}): page_trigger manual; "
                               f"trigger {json.dumps(trigger, sort_keys=True)} set to no schedule")
                    print(f"{stamp} POLICY {message}", flush=True)
                    found("INFO", message)
            elif refreshes_too_often(trigger):
                findings += 1
                cron = staggered_cron(nightly, window, bank["id"], page["id"])
                fixed = {**trigger, "refresh_after_consolidation": False, "refresh_cron": cron}
                if sub_daily(trigger.get("full_refresh_cron")):
                    fixed["full_refresh_cron"] = None
                api.update_page_trigger(bank["id"], page["id"], fixed)
                message = (f"bank {bank['id']} page {page['id']} ({page.get('name')}): trigger "
                           f"{json.dumps(trigger, sort_keys=True)} reset to nightly '{cron}'")
                print(f"{stamp} FINDING {message}", flush=True)
                found("FAIL", message)
    if settings["SYNEDARA_AI"] == "on":
        for level, message in provider_results(install, runner, settings):
            if level == "FAIL":
                findings += 1
            print(f"{stamp} {'FINDING' if level == 'FAIL' else level} {message}", flush=True)
            found(level, message)
    if not findings:
        print(f"{stamp} OK no findings", flush=True)
        found("OK", "no findings")
    return 1 if findings else 0


# --- provider verification (guide 6.4) ---------------------------------------------------

PROBE = Path(__file__).with_name("llm_probe.py")
PROBE_PREFIX = "SYNEDARA-PROBE "


def verify_llms(runner):
    """Every configured LLM verified on its own, inside the engine, through upstream's construction path
    (llm_probe.py). Returns the probe's rows."""
    result = runner.run(["docker", "exec", "-i", ENGINE, "python3", "-I", "-"], input_text=PROBE.read_text(),
                        check=False, timeout=1200)
    try:
        rows = [json.loads(line[len(PROBE_PREFIX):]) for line in (result.stdout or "").splitlines()
                if line.startswith(PROBE_PREFIX)]
    except json.JSONDecodeError as e:
        raise SynedaraError(f"the LLM verification in the engine gave an unreadable result ({e})")
    fields = ("slot", "role", "provider", "model", "status", "error")
    if not all(isinstance(r, dict) and all(k in r for k in fields) for r in rows):
        raise SynedaraError("the LLM verification in the engine gave an unreadable result (unexpected rows)")
    if not rows:
        tail = "\n".join((result.stderr or result.stdout or "").strip().splitlines()[-5:])
        raise SynedaraError(f"the LLM verification in the engine gave no result (exit {result.returncode}): {tail}")
    return rows


def provider_results(install, runner, settings):
    """[(level, message)]: FAIL for a failing primary or member (also when others pass), WARNING for an
    exhausted quota, OK otherwise; plus the openai model-list check."""
    results = []
    try:
        for message in check_provider(install, settings):
            results.append(("OK", message))
    except SynedaraError as e:
        results.append(("FAIL", str(e)))
    try:
        rows = verify_llms(runner)
    except SynedaraError as e:
        return results + [("FAIL", str(e))]
    for row in rows:
        where = ("" if row["slot"] == "default" else f"{row['slot']} ") + row["role"]
        label = f"LLM {where} {row['provider']}/{row['model']}"
        if row["status"] == "ok":
            results.append(("OK", f"{label}: verified"))
        elif row["status"] == "quota":
            results.append(("WARNING", f"{label}: quota exhausted ({row['error']})"))
        else:
            results.append(("FAIL", f"{label}: {row['error']}"))
    return results


def check_provider(install, settings):
    """openai only: the configured models are still offered (primary and openai failover members)."""
    from .util import read_env
    llm = read_env(install.llm_env_file)
    chain = [("primary", settings["SYNEDARA_LLM_PROVIDER"], "HINDSIGHT_API_LLM_")]
    n = 1
    while llm.get(f"HINDSIGHT_API_LLM_{n}_PROVIDER"):
        chain.append((f"member {n}", llm[f"HINDSIGHT_API_LLM_{n}_PROVIDER"], f"HINDSIGHT_API_LLM_{n}_"))
        n += 1
    passed = []
    for role, provider, prefix in chain:
        model, key = llm.get(prefix + "MODEL"), llm.get(prefix + "API_KEY")
        if (provider or "").strip().lower() != "openai" or not model or not key:
            continue
        base = (llm.get(prefix + "BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        listing = Api(base, key).get("/models")
        if model not in {m.get("id") for m in listing.get("data", [])}:
            raise SynedaraError(f"LLM {role} openai/{model}: no longer offered by {base}")
        passed.append(f"LLM {role} openai/{model}: offered by {base}")
    return passed


# --- backup / restore --------------------------------------------------------------------

def backup(install, runner, settings, cold=False, leave_stopped=False):
    target = new_dir(install.runtime / "backups", now_stamp())
    stack = Stack(install, runner)
    online = settings["SYNEDARA_ACCESS"] == "online"
    engine_image = (stack.inspect(ENGINE) or {}).get("Config", {}).get("Image")
    manifest = {"created": target.name, "method": "cold" if cold else "logical",
                "synedara": (REPO / "VERSION").read_text().strip(), "engine_image": engine_image,
                "parts": []}
    if cold:
        stack.compose(settings, "stop")
        runner.run(["docker", "cp", f"{ENGINE}:{ENGINE_DATA}", str(target / "engine-pg0")], timeout=DATA_COPY_TIMEOUT)
        manifest["parts"].append("engine-pg0")
    else:
        stack.exec(ENGINE, ["hindsight-admin", "backup", "/tmp/synedara-backup.zip"], timeout=3600)
        runner.run(["docker", "cp", f"{ENGINE}:/tmp/synedara-backup.zip", str(target / "engine.zip")],
                   timeout=DATA_COPY_TIMEOUT)
        stack.exec(ENGINE, ["rm", "-f", "/tmp/synedara-backup.zip"], check=False)
        manifest["parts"].append("engine.zip")
    if online:
        if not cold:
            stack.compose(settings, "stop", "auth")  # its embedded database is copied only at rest
        runner.run(["docker", "cp", f"{AUTH}:{AUTH_DATA}", str(target / "auth-data")], timeout=DATA_COPY_TIMEOUT)
        manifest["parts"].append("auth-data")
        if not cold:
            stack.compose(settings, "start", "auth")
    if cold and not leave_stopped:
        stack.compose(settings, "start")
    write_text_atomic(target / "manifest.json", json.dumps(manifest, indent=2) + "\n", 0o600)
    return target


def cmd_backup(install, runner, args):
    path = backup(install, runner, install.settings(), cold=args.cold)
    info(f"Backup written: {path}")
    return 0


def replace_volume(runner, image, volume, source, owner):
    """Replace a volume's contents with `source` (a directory), as root in a throwaway container."""
    runner.run(["docker", "run", "--rm", "--user", "0", "--entrypoint", "sh",
                "-v", f"{volume}:/target", "-v", f"{Path(source).resolve()}:/source:ro", image, "-c",
                f"find /target -mindepth 1 -delete && cp -a /source/. /target/ && chown -R {owner} /target"],
               timeout=3600)


def restore(install, runner, settings, source, *, engine_image=None, take_backup=True):
    source = Path(source)
    stack = Stack(install, runner)
    engine_zip, engine_pg0, auth_data = source / "engine.zip", source / "engine-pg0", source / "auth-data"
    if not (engine_zip.exists() or engine_pg0.is_dir() or auth_data.is_dir()):
        raise SynedaraError(f"{source}: no engine.zip, engine-pg0/ or auth-data/ to restore")
    if auth_data.is_dir() and settings["SYNEDARA_ACCESS"] != "online":
        raise SynedaraError("the backup holds Keycloak data but this install has access=local")
    if take_backup:
        before = backup(install, runner, settings, cold=engine_pg0.is_dir())
        info(f"Current data saved first: {before}")
    image = engine_image or stack.config(settings)["services"]["engine"]["image"]
    if engine_pg0.is_dir() or auth_data.is_dir():
        stack.compose(settings, "stop")
        if engine_pg0.is_dir():
            replace_volume(runner, image, "synedara_engine_data", engine_pg0, "1000:1000")
        if auth_data.is_dir():
            replace_volume(runner, image, "synedara_auth_data", auth_data, "1000:0")
        stack.compose(settings, "up", "-d", engine_image=engine_image)
        stack.wait_serving(timeout=1800)  # an older database is migrated by the engine on start
    if engine_zip.exists():
        copy_into_engine(runner, engine_zip, "/tmp/synedara-restore.zip")
        stack.exec(ENGINE, ["hindsight-admin", "restore", "/tmp/synedara-restore.zip", "--yes"], timeout=3600)
        stack.exec(ENGINE, ["rm", "-f", "/tmp/synedara-restore.zip"], check=False)


def cmd_restore(install, runner, args):
    settings = install.settings()
    if not confirm(f"Restore from {args.source}? This REPLACES the current data (a backup of it is taken first).",
                   args.yes, key="restore"):
        raise SynedaraError("not confirmed", code=2)
    restore(install, runner, settings, args.source)
    release_other_workers(Stack(install, runner), settings, args.yes)
    info("Restored.")
    return 0


def cmd_release_workers(install, runner, args):
    """The release step of restore on its own: answering it never needs the restore run again."""
    release_other_workers(Stack(install, runner), install.settings(), args.yes)
    return 0


WORKER_LINE = re.compile(r"^Worker: (\S+) \((\d+) task")


def release_other_workers(stack, settings, assume_yes):
    """Data from another host can hold tasks claimed by its worker id. The engine recovers claimed tasks
    on start only for its own id, so release the others (hindsight-admin worker-status and
    decommission-worker, admin/cli.py:1612, 1484 at v1.1.0)."""
    own = settings["SYNEDARA_ENGINE_WORKER_ID"]
    status = stack.exec(ENGINE, ["hindsight-admin", "worker-status"], timeout=600)
    others = [(m.group(1), int(m.group(2))) for m in map(WORKER_LINE.match, (status.stdout or "").splitlines())
              if m and m.group(1) not in (own, "unknown")]
    if not others:
        info("  no tasks held by other worker ids")
        return []
    listing = ", ".join(f"{wid} ({n} task(s))" for wid, n in others)
    info(f"  tasks still claimed by other worker ids: {listing}")
    if not confirm(f"Release them back to pending, for this engine ({own}) to run?", assume_yes,
                   key="release-workers"):
        warn("not released: these tasks stay claimed until released with `synedara release-workers`")
        return []
    for wid, _ in others:
        result = stack.exec(ENGINE, ["hindsight-admin", "decommission-worker", wid, "--yes"], timeout=600)
        info(f"  {(result.stdout or '').strip().splitlines()[-1] if (result.stdout or '').strip() else wid}")
    return [wid for wid, _ in others]


# --- snapshot ----------------------------------------------------------------------------

def snapshot(install, runner, action, *paths, url=None):
    """Thin wrapper over ops/snapshot.py: maps the install's address and tenant key to its inputs."""
    settings, secrets = install.settings(), install.secrets()
    with tempfile.NamedTemporaryFile("w", prefix="synedara-snapshot-", delete=False) as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(f"HINDSIGHT_API_TENANT_API_KEY={secrets['SYNEDARA_TENANT_API_KEY']}\n")
        secrets_file = f.name
    try:
        env = {**os.environ, "HINDSIGHT_API_URL": url or local_api_url(settings),
               "HINDSIGHT_SECRETS_FILE": secrets_file, "NO_PROXY": "127.0.0.1,localhost"}
        result = runner.run([sys.executable, str(SNAPSHOT), action, *map(str, paths)], env=env, check=False,
                            timeout=1800)
        if action == "take" and Path(paths[0]).exists():
            os.chmod(paths[0], 0o600)  # it holds every bank's settings; ops/snapshot.py keeps the umask's mode
        return result
    finally:
        os.unlink(secrets_file)


def cmd_snapshot(install, runner, args):
    if args.action == "take":
        result = snapshot(install, runner, "take", args.paths[0], url=args.url)
    else:
        if len(args.paths) != 2:
            raise SynedaraError("snapshot compare needs BASELINE CANDIDATE")
        result = snapshot(install, runner, "compare", *args.paths)
    sys.stdout.write(result.stdout or "")
    sys.stderr.write(result.stderr or "")
    return result.returncode


# --- upgrade (guide §10.2) ---------------------------------------------------------------

def split_differences(compare_output):
    lines = [line for line in compare_output.splitlines() if line.strip() and not line.startswith("IDENTICAL")]
    counts = [line for line in lines if ": counts." in line or line.startswith("bank list differs")]
    return counts, [line for line in lines if line not in counts]


def cmd_upgrade(install, runner, args):
    settings = install.settings()
    stack = Stack(install, runner)
    current = (stack.inspect(ENGINE) or {}).get("Config", {}).get("Image")
    if not current:
        raise SynedaraError("the engine is not running; start it before upgrading")
    target = settings.get("SYNEDARA_ENGINE_IMAGE_OVERRIDE") or settings["SYNEDARA_ENGINE_IMAGE_PIN"]
    if target == current:
        info(f"Already on {target}.")
        return 0
    info(f"Upgrade {current} -> {target}")
    record = {"from": current, "to": target, "outcome": "failed", "counts": [], "shape": []}
    try:
        return upgrade(install, runner, args, settings, stack, current, target, record)
    except BaseException as e:
        record["error"] = str(e) or type(e).__name__
        raise
    finally:  # the last upgrade, for the Console: its shape differences can be accepted there
        write_text_atomic(install.runtime / "last-upgrade.json", json.dumps(
            {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), **record}) + "\n", 0o600)


def upgrade(install, runner, args, settings, stack, current, target, record):
    info("1/6 preflight: pulling the target image ...")
    runner.run(["docker", "pull", target], timeout=3600)
    work = new_dir(install.runtime / "backups", f"upgrade-{now_stamp()}")
    info("2/6 snapshot and cold backup ...")
    before = work / "snapshot-before.json"
    taken = snapshot(install, runner, "take", before)
    if taken.returncode != 0:
        raise SynedaraError(f"snapshot before upgrade failed:\n{taken.stderr or taken.stdout}")
    saved = backup(install, runner, settings, cold=True, leave_stopped=True)
    info(f"    backup {saved}")
    try:
        info("3/6 starting the engine on the target image (it migrates its own database) ...")
        stack.compose(settings, "up", "-d", engine_image=target)
        stack.wait_serving(timeout=1800)
        info("4/6 health OK; comparing snapshots ...")
        after = work / "snapshot-after.json"
        taken = snapshot(install, runner, "take", after)
        if taken.returncode != 0:
            raise SynedaraError(f"snapshot after upgrade failed:\n{taken.stderr or taken.stdout}")
        compared = snapshot(install, runner, "compare", before, after)
        if compared.returncode not in (0, 1):
            raise SynedaraError(f"snapshot compare failed:\n{compared.stderr}")
        counts, shape = split_differences(compared.stdout or "")
        record.update(counts=counts, shape=shape)
        if counts:
            raise SynedaraError("counts differ after the upgrade:\n  " + "\n  ".join(counts))
        if shape:
            accept_differences(shape, args)
    except SynedaraError as e:
        warn(f"upgrade failed: {e}")
        info("5/6 rolling back: restoring the backup and starting the previous image ...")
        restore(install, runner, settings, saved, engine_image=current, take_backup=False)
        install.save_state(engine_image=current)
        record["outcome"] = "rolled back"
        raise SynedaraError(f"upgrade failed and was rolled back to {current}: {e}")
    install.save_state(engine_image=target, last_upgrade={"from": current, "to": target, "work": str(work)})
    record["outcome"] = "upgraded"
    info(f"6/6 upgraded to {target}.")
    info(f"Clients must now run coding-agents plugin {plugin_version()}: on each client machine run "
         "`synedara-client update`.")
    return 0


def accept_differences(shape, args):
    print("Per-bank settings changed shape:\n  " + "\n  ".join(shape))
    if args.accept_diff:
        accepted = {line.strip() for line in Path(args.accept_diff).read_text().splitlines() if line.strip()}
        unaccepted = [line for line in shape if line.strip() not in accepted]
        if unaccepted:
            raise SynedaraError("differences not in --accept-diff:\n  " + "\n  ".join(unaccepted))
        info("    all differences listed in --accept-diff: accepted")
        return
    if not confirm("Accept these differences?", False, key="upgrade-differences"):
        raise SynedaraError("differences not accepted")
