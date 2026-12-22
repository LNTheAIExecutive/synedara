"""The engine's own LLM facts before the engine runs (guide Phase 7.3): its provider list and a connection
test, each in a throwaway container of the engine image. Nothing is written; credentials go in a file
(--env-file), never on the command line.

Providers: Hindsight's valid names are a local list in LLMProvider.__init__ (engine/llm_wrapper.py:1089-1123
at v1.3.0); its importable equal is config.PROVIDER_DEFAULT_MODELS (config.py:1337-1370: the same names
without litellmrouter), with provider_auth.requires_api_key (provider_auth.py:16-57).
"""
import json

from .operations import PROBE, PROBE_PREFIX
from .util import SynedaraError

LIST_PROVIDERS = """
import json
from hindsight_api.config import PROVIDER_DEFAULT_MODELS
from hindsight_api.provider_auth import requires_api_key
names = sorted(set(PROVIDER_DEFAULT_MODELS) | {"litellmrouter"})
print(json.dumps([{"name": n, "requires_key": requires_api_key(n), "default_model": PROVIDER_DEFAULT_MODELS.get(n)}
                  for n in names]))
"""


def engine_image(settings):
    return settings.get("SYNEDARA_ENGINE_IMAGE_OVERRIDE") or settings["SYNEDARA_ENGINE_IMAGE_PIN"]


def running_engine_image(install):
    """The image the engine runs (recorded by install and upgrade; a new pin in the checkout waits for `upgrade`),
    else, before the first install, the configured one."""
    return install.state().get("engine_image") or engine_image(install.settings())


def ensure_image(runner, image):
    if runner.run(["docker", "image", "inspect", image], check=False).returncode != 0:
        runner.run(["docker", "pull", image], timeout=3600)


def providers(install, runner):
    """[{name, requires_key, default_model}] from the engine image (pulled when missing)."""
    image = running_engine_image(install)
    ensure_image(runner, image)
    result = runner.run(["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint", "python3", image, "-I",
                         "-"], input_text=LIST_PROVIDERS, check=False, timeout=300)
    try:
        rows = json.loads((result.stdout or "").strip().splitlines()[-1])
        if not all(isinstance(r, dict) and isinstance(r.get("name"), str) for r in rows):
            raise ValueError("unexpected rows")
    except (ValueError, IndexError) as e:
        tail = "\n".join((result.stderr or result.stdout or "").strip().splitlines()[-3:])
        raise SynedaraError(f"the engine image gave no provider list ({e}): {tail}")
    return rows


def test(install, runner, provider, llm_env):
    """The probe's rows (llm_probe.py) for the LLM settings in `llm_env` (a 0600 file) and `provider`."""
    image = running_engine_image(install)
    ensure_image(runner, image)
    result = runner.run(["docker", "run", "--rm", "-i", "--env-file", str(llm_env),
                         "-e", f"HINDSIGHT_API_LLM_PROVIDER={provider.strip().lower()}",
                         "--entrypoint", "python3", image, "-I", "-"],
                        input_text=PROBE.read_text(), check=False, timeout=1200)
    try:
        rows = [json.loads(line[len(PROBE_PREFIX):]) for line in (result.stdout or "").splitlines()
                if line.startswith(PROBE_PREFIX)]
    except ValueError as e:
        raise SynedaraError(f"the connection test gave an unreadable result ({e})")
    if not rows:
        tail = "\n".join((result.stderr or result.stdout or "").strip().splitlines()[-3:])
        raise SynedaraError(f"the connection test gave no result (exit {result.returncode}): {tail}")
    return rows


def verify(install, runner):
    """The in-engine per-LLM verification (operations.verify_llms), recorded for the Console with its time."""
    from datetime import datetime, timezone
    from .operations import verify_llms
    from .util import write_text_atomic
    rows = verify_llms(runner)
    write_text_atomic(install.runtime / "llm-verification.json", json.dumps(
        {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "rows": rows}) + "\n", 0o600)
    return rows


def print_rows(rows):
    for row in rows:
        where = ("" if row.get("slot") == "default" else f"{row.get('slot')} ") + str(row.get("role"))
        print(f"{row.get('status', '?'):7} LLM {where} {row.get('provider')}/{row.get('model')}"
              + (f": {row['error']}" if row.get("error") else ""))
    return 0 if all(r.get("status") in ("ok", "quota") for r in rows) else 1


def cmd_llm(install, runner, args):
    if args.action == "providers":
        print(json.dumps(providers(install, runner)))
        return 0
    if args.action == "verify":
        return print_rows(verify(install, runner))
    if not args.provider or not args.llm_env:
        raise SynedaraError("llm test needs --provider and --llm-env FILE (mode 0600)")
    from .lifecycle import private_env_file
    private_env_file(args.llm_env, "--llm-env")  # it holds credentials: 0600 or stricter
    rows = test(install, runner, args.provider, args.llm_env)
    return print_rows(rows)
