"""Settings, banks and secrets of one install, and their validation.

Layout of the runtime directory (guide §3.3), outside git:
  settings.env     the SYNEDARA_* settings set for this install (over stack/images.env and defaults.env)
  banks.json       bank entries with their full configuration (banks.py); SYNEDARA_BANKS is derived from it
  secrets.env      0600, generated or imported, never printed
  engine.env       0600, further engine settings passed through unchanged (guide §6.8)
  engine-llm.env   0600, ai=on: model, credentials, failover, consolidation model
  rendered/        0600 files rendered from templates (agentgateway config, MCP token)
  instructions.md  the operator's agent instructions (guide 6.7)
  clients.json     0600, registry of enrolled client machines (guide 6.6)
  state.json       what the CLI did (installed version, model weights, schedules)
  backups/, logs/, llm/
"""
import ipaddress
import json
import os
import re
import secrets as _secrets
import ssl
from pathlib import Path
from urllib.parse import urlparse

from . import cron
from .banks import EXAMPLE_HINT, KEY_INSTEAD, WEBHOOK_SECRET_PREFIX, entry_problems
from .util import SynedaraError, read_env, write_env, write_text_atomic

REPO = Path(__file__).resolve().parents[2]
STACK = REPO / "stack"
DEFAULT_RUNTIME = Path.home() / "synedara-runtime"

SECRET_KEYS_ALWAYS = ("SYNEDARA_TENANT_API_KEY", "SYNEDARA_MCP_TOKEN", "SYNEDARA_ADMIN_UI_KEY")
SECRET_KEYS_ONLINE = ("SYNEDARA_KC_ADMIN_USER", "SYNEDARA_KC_ADMIN_PASSWORD", "SYNEDARA_MCP_OAUTH_USER_PASSWORD")
ONLINE_REQUIRED = (
    "SYNEDARA_MCP_HOSTNAME", "SYNEDARA_AUTH_HOSTNAME", "SYNEDARA_MCP_URL", "SYNEDARA_AUTH_URL",
    "SYNEDARA_AUTH_ADMIN_URL", "SYNEDARA_REALM", "SYNEDARA_MCP_DEFAULT_BANK",
)
PORT_KEYS = ("SYNEDARA_LAN_PORT", "SYNEDARA_PUBLIC_PORT", "SYNEDARA_AUTH_ADMIN_PORT", "SYNEDARA_ENROLL_PORT",
             "SYNEDARA_CONSOLE_PORT")
# Pass-through keys: engine.env takes HINDSIGHT_API_* settings; engine-llm.env the LLM family.
PASS_THROUGH_PREFIX = "HINDSIGHT_API_"
LLM_PREFIXES = ("HINDSIGHT_API_LLM_", "HINDSIGHT_API_CONSOLIDATION_LLM_", "HINDSIGHT_API_RETAIN_LLM_",
                "HINDSIGHT_API_REFLECT_LLM_", "HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_",
                "HINDSIGHT_API_VLM_")  # the vision LLM (memory_engine.py:3287-3347 at v1.3.0), verified with the rest
# Names that hold credentials: never accepted on the command line, only from a file (guide 6.2). A key or
# token is a whole name segment (*_TOKENS limits, TOKENIZER_*, *_TOKEN_PATH are settings); database URLs
# and LiteLLM router configs carry passwords and keys in their value (config.py:154-158, 2633-2648).
SECRET_NAME = re.compile(r"(_KEY$|_KEY_|_TOKEN$|SECRET|PASSWORD|(?<!_DEBUG)_HEADERS|CREDENTIALS|DATABASE_URL$"
                         r"|LITELLMROUTER_CONFIG$)")
# Bank ids: what the engine accepts in a URL path segment, kept conservative.
BANK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
WORKER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
HEALTH_SERVICES = ("ENGINE", "GATEWAY", "EMBEDDINGS", "AUTH")  # SYNEDARA_<service>_HEALTH_* (guide 6.3)
DURATION = re.compile(r"^([0-9]+(ms|s|m|h))+$")  # a compose duration, e.g. 30s, 1m30s
CPUS = re.compile(r"^[0-9]+(\.[0-9]+)?$")
MEMORY = re.compile(r"^[0-9]+(\.[0-9]+)?([kmgt]i?b?|b)$", re.IGNORECASE)  # compose's mem_limit (go-units)
WHOLE = re.compile(r"^[0-9]+$")
# A Docker image reference (distribution's grammar): [registry[:port]/]path[:tag][@sha256:hex]; the registry
# may have upper case or be [IPv6]; a path component's separators are `.`, `_`, `__` or dashes.
_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
IMAGE = re.compile(r"^(?:(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*"
                   r"|\[[0-9A-Fa-f:]+\])(?::[0-9]+)?/)?" + _COMPONENT + r"(?:/" + _COMPONENT + r")*"
                   r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[0-9a-f]{64})?$")
MIN_MEMORY = 6 * 1024 ** 2  # Docker refuses a memory limit below 6 MB
MIN_CPUS = 0.01  # and fewer CPUs than this
CONSOLE_KEYS = ("SYNEDARA_CONSOLE_BIND", "SYNEDARA_CONSOLE_PORT", "SYNEDARA_CONSOLE_TLS", "SYNEDARA_CONSOLE_TLS_CERT",
                "SYNEDARA_CONSOLE_TLS_KEY")  # what the Console reads at its start
BIND_KEYS = ("SYNEDARA_LAN_BIND", "SYNEDARA_PUBLIC_BIND", "SYNEDARA_AUTH_ADMIN_BIND", "SYNEDARA_ENROLL_BIND",
             "SYNEDARA_CONSOLE_BIND")
RESOURCE_SERVICES = ("ENGINE", "EMBEDDINGS", "GATEWAY", "AUTH", "MCP")
# The reranker providers of the pinned engine (engine/cross_encoder.py create_cross_encoder at v1.3.0); it has
# no `none`. `typesafe` is deprecated upstream; `hindsight` is the hosted one (its key as an engine setting).
RERANKERS = ("local", "tei", "cohere", "openrouter", "flashrank", "onnx", "litellm", "litellm-sdk", "zeroentropy",
             "siliconflow", "nvidia", "google", "alibaba", "typesafe", "hindsight", "rrf", "jina-mlx")
OWN_ONLY = "settings_own_only"  # state.json: settings.env holds only the settings set for the install
MINIMUMS = ("SYNEDARA_MIN_RAM_MB_LOCAL", "SYNEDARA_MIN_RAM_MB_ONLINE", "SYNEDARA_MIN_DISK_GB_LOCAL",
            "SYNEDARA_MIN_DISK_GB_ONLINE")
WEBHOOK_KEY = "SYNEDARA_ALERT_SLACK_WEBHOOK"  # Slack incoming webhook for LLM alerts (guide Phase 8), a secret
SLACK_HOSTS = ("hooks.slack.com", "hooks.slack-gov.com")
ALERT_NUMBERS = (("SYNEDARA_ALERT_FAILURES", 1, 1000), ("SYNEDARA_ALERT_WINDOW_MINUTES", 1, 1440),
                 ("SYNEDARA_ALERT_RECHECK_MINUTES", 5, 1440))
# Engine tuning: (setting, lowest, highest). A reflect wall timeout of 0 means none (engine semantics).
ENGINE_NUMBERS = (("SYNEDARA_ENGINE_THREADS", 1, 256), ("SYNEDARA_RERANKER_CANDIDATES_LOW", 0, 100000),
                  ("SYNEDARA_REFLECT_MAX_ITERATIONS", 1, 100), ("SYNEDARA_REFLECT_WALL_TIMEOUT", 0, 86400))
AUTO_INJECT = ("reflect", "pages", "recall", "none")  # the plugin's autoInject modes (config.ts:577)
HOSTNAME = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


class Install:
    """One install: the checkout's stack files plus its runtime directory."""

    def __init__(self, runtime_dir=None):
        self.runtime = Path(runtime_dir or os.environ.get("SYNEDARA_RUNTIME_DIR") or DEFAULT_RUNTIME).resolve()

    # paths
    @property
    def settings_file(self):
        return self.runtime / "settings.env"

    @property
    def secrets_file(self):
        return self.runtime / "secrets.env"

    @property
    def banks_file(self):
        return self.runtime / "banks.json"

    @property
    def engine_env_file(self):
        return self.runtime / "engine.env"

    @property
    def llm_env_file(self):
        return self.runtime / "engine-llm.env"

    @property
    def instructions_file(self):
        return self.runtime / "instructions.md"

    @property
    def accepted_bank_diff_file(self):
        return self.runtime / "bank-diff-accepted"

    @property
    def rendered(self):
        return self.runtime / "rendered"

    @property
    def state_file(self):
        return self.runtime / "state.json"

    def exists(self):
        return self.settings_file.exists()

    # values
    def pins(self):
        return read_env(STACK / "images.env")

    def defaults(self):
        return read_env(STACK / "defaults.env")

    def own_settings(self):
        return read_env(self.settings_file)

    def settings(self):
        """images.env < defaults.env < settings.env, the order compose reads them in. A pin is never set per install:
        one an older install copied into settings.env is not read, here or by compose (Stack.env)."""
        pins = self.pins()
        return {**pins, **self.defaults(), **{k: v for k, v in self.own_settings().items() if k not in pins}}

    def secrets(self):
        return read_env(self.secrets_file)

    def banks(self):
        if not self.banks_file.exists():
            return []
        try:
            banks = json.loads(self.banks_file.read_text())
        except json.JSONDecodeError as e:
            raise SynedaraError(f"{self.banks_file}: {e}")
        return banks

    def state(self):
        if not self.state_file.exists():
            return {}
        return json.loads(self.state_file.read_text())

    def save_state(self, **changes):
        state = {**self.state(), **changes}
        write_text_atomic(self.state_file, json.dumps(state, indent=2, sort_keys=True) + "\n", 0o600)
        return state

    # writes
    def save_settings(self, own):
        """The settings set for this install only: a pin or untouched default copied here would hide every later
        change of the checkout's stack/images.env and stack/defaults.env (compose reads this file last)."""
        own = {k: v for k, v in own.items() if k.startswith("SYNEDARA_")}
        write_env(self.settings_file, own, header="Synedara settings set for this install (written by `synedara`; "
                  "edit with `synedara configure`).\nImage pins and defaults come from the checkout's stack/.",
                  mode=0o600)
        if not self.state().get(OWN_ONLY):
            self.save_state(**{OWN_ONLY: True})

    def migrate_settings(self):
        """Once, for an install whose settings.env was written with the pins and defaults of its checkout: those
        copies are removed (their keys returned). A value set equal to its default cannot be told from a copy; it
        follows the default from now on."""
        if not self.exists() or self.state().get(OWN_ONLY):
            return []
        own, pins, defaults = self.own_settings(), self.pins(), self.defaults()
        copies = sorted(k for k, v in own.items() if k in pins or defaults.get(k) == v)
        if copies:
            self.save_settings({k: v for k, v in own.items() if k not in copies})
        else:
            self.save_state(**{OWN_ONLY: True})
        return copies

    def save_banks(self, banks):
        write_text_atomic(self.banks_file, json.dumps(banks, indent=2) + "\n", 0o600)

    def save_secrets(self, values):
        write_env(self.secrets_file, values, header="Synedara secrets. Never print or commit this file.", mode=0o600)


def extra_lan_ports(settings):
    """SYNEDARA_EXTRA_LAN_PORTS: further host ports for the LAN listener (guide §6.6), as
    comma-separated `port` or `bind:port`; the bind defaults to SYNEDARA_LAN_BIND."""
    ports = []
    for item in filter(None, (x.strip() for x in settings.get("SYNEDARA_EXTRA_LAN_PORTS", "").split(","))):
        bind, _, port = item.rpartition(":")
        bind = bind.strip("[]") or settings["SYNEDARA_LAN_BIND"]
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            raise SynedaraError(f"SYNEDARA_EXTRA_LAN_PORTS: {item!r} is not port or bind:port")
        ports.append((bind, port))
    return ports


def local_api_url(settings):
    """The LAN listener as reached from this host: its bind address, or loopback for a wildcard."""
    bind = settings.get("SYNEDARA_LAN_BIND", "")
    host = "127.0.0.1" if bind in ("", "0.0.0.0") else ("[::1]" if bind == "::" else
                                                         (f"[{bind}]" if ":" in bind else bind))
    return f"http://{host}:{settings['SYNEDARA_LAN_PORT']}"


# --- validation --------------------------------------------------------------------------

def validate_banks(banks):
    if not banks:
        raise SynedaraError("banks must not be empty: an empty allowlist would let every bank be written")
    seen = set()
    for bank in banks:
        bank_id = bank.get("id", "")
        if "id" not in bank:
            instead = [k for k in bank if KEY_INSTEAD.get(k) == "id"]
            if instead:
                raise SynedaraError(f"a bank entry has no 'id': it has {instead[0]!r}, use 'id' instead; {EXAMPLE_HINT}")
        if not isinstance(bank_id, str) or not BANK_ID.match(bank_id):
            raise SynedaraError(f"invalid bank id {bank_id!r}: letters, digits, '.', '_', '-', up to 64, "
                                "starting with a letter or digit")
        if bank_id in seen:
            raise SynedaraError(f"bank {bank_id!r} listed twice")
        problems = entry_problems(bank)
        if problems:
            hint = [EXAMPLE_HINT] if any("unknown key" in p for p in problems) else []
            raise SynedaraError("\n  - ".join(["banks file:"] + problems + hint))
        seen.add(bank_id)


def _check_url(key, value, schemes=("http", "https")):
    parsed = urlparse(value)
    if parsed.scheme not in schemes or not parsed.netloc or parsed.path not in ("", "/") or parsed.query:
        raise SynedaraError(f"{key}={value!r}: expected {'/'.join(schemes)}://host[:port] without a path")


URL_KEYS = ("SYNEDARA_LAN_URL", "SYNEDARA_MCP_URL", "SYNEDARA_AUTH_URL", "SYNEDARA_AUTH_ADMIN_URL")


def without_trailing_slash(settings):
    """A URL setting saved once, without the one trailing slash a person may type: the realm audience, the MCP
    edge's issuer and audience, and KC_HOSTNAME all read the same value."""
    return {k: (v[:-1] if k in URL_KEYS and isinstance(v, str) and urlparse(v).path == "/" else v)
            for k, v in settings.items()}


def validate(settings, banks):
    """Raise on the first problem; return the settings with SYNEDARA_BANKS derived from banks and URL settings
    without a trailing slash."""
    validate_banks(banks)
    settings = {**without_trailing_slash(settings), "SYNEDARA_BANKS": ",".join(b["id"] for b in banks)}
    if settings.get("SYNEDARA_AI") not in ("off", "on"):
        raise SynedaraError(f"SYNEDARA_AI must be off or on, got {settings.get('SYNEDARA_AI')!r}")
    if settings.get("SYNEDARA_ACCESS") not in ("local", "online"):
        raise SynedaraError(f"SYNEDARA_ACCESS must be local or online, got {settings.get('SYNEDARA_ACCESS')!r}")
    if not WORKER_ID.match(settings.get("SYNEDARA_ENGINE_WORKER_ID", "")):
        raise SynedaraError("SYNEDARA_ENGINE_WORKER_ID: letters, digits, '.', '_', '-', up to 128")
    for service in HEALTH_SERVICES:
        for key in (f"SYNEDARA_{service}_HEALTH_INTERVAL", f"SYNEDARA_{service}_HEALTH_START_PERIOD"):
            if not DURATION.match(settings.get(key, "")):
                raise SynedaraError(f"{key} must be a duration such as 30s or 3m, got {settings.get(key)!r}")
        key = f"SYNEDARA_{service}_HEALTH_RETRIES"
        if not settings.get(key, "").isdigit() or int(settings[key]) < 1:
            raise SynedaraError(f"{key} must be a whole number of at least 1, got {settings.get(key)!r}")
    nightly = settings.get("SYNEDARA_GUARD_NIGHTLY_CRON", "").split()
    if len(nightly) != 5 or not (nightly[0].isdigit() and int(nightly[0]) < 60
                                 and nightly[1].isdigit() and int(nightly[1]) < 24):
        raise SynedaraError("SYNEDARA_GUARD_NIGHTLY_CRON must be a daily cron with a fixed minute and hour, "
                            f"e.g. '0 3 * * *', got {settings.get('SYNEDARA_GUARD_NIGHTLY_CRON')!r}")
    for key in ("SYNEDARA_SCHEDULE_GUARD", "SYNEDARA_SCHEDULE_CHECK", "SYNEDARA_SCHEDULE_WATCH"):
        try:
            cron.parse(settings.get(key, ""))
        except SynedaraError as e:
            raise SynedaraError(f"{key}: {e}")
    for key, low, high in (*ALERT_NUMBERS, *ENGINE_NUMBERS):
        value = settings.get(key, "")
        if not WHOLE.match(value) or not low <= int(value) <= high:
            raise SynedaraError(f"{key} must be a whole number from {low} to {high}, got {value!r}")
    window = settings.get("SYNEDARA_GUARD_RESET_WINDOW_MINUTES", "")
    if not window.isdigit() or not 1 <= int(window) <= 1440:
        raise SynedaraError(f"SYNEDARA_GUARD_RESET_WINDOW_MINUTES must be 1 to 1440, got {window!r}")
    if nightly[2:] != ["*", "*", "*"] and int(nightly[1]) * 60 + int(nightly[0]) + int(window) > 1440:
        raise SynedaraError("SYNEDARA_GUARD_RESET_WINDOW_MINUTES: the window would cross midnight, which changes "
                            "the day of a cron restricted to certain days")
    for key in BIND_KEYS:
        try:
            ipaddress.ip_address(settings.get(key, ""))
        except ValueError:
            raise SynedaraError(f"{key} must be an IP address (0.0.0.0 for every one), got {settings.get(key)!r}")
    for service in RESOURCE_SERVICES:
        cpus, memory = settings.get(f"SYNEDARA_{service}_CPUS", ""), settings.get(f"SYNEDARA_{service}_MEMORY", "")
        if not CPUS.match(cpus) or float(cpus) < MIN_CPUS:
            raise SynedaraError(f"SYNEDARA_{service}_CPUS must be a number of CPUs of at least {MIN_CPUS}, such as 2 "
                                f"or 0.5, got {cpus!r}")
        if not MEMORY.match(memory) or memory_bytes(memory) < MIN_MEMORY:
            raise SynedaraError(f"SYNEDARA_{service}_MEMORY must be an amount with a unit of at least 6m, such as "
                                f"512m or 4g, got {memory!r}")
    proxies = settings.get("SYNEDARA_PUBLIC_TRUSTED_PROXIES", "").split()
    for proxy in proxies or [""]:
        if proxy != "private_ranges":
            try:  # an address, or one with a prefix length (Caddy takes no netmask and no zone)
                if "%" in proxy or ("/" in proxy and not proxy.rsplit("/", 1)[1].isdigit()):
                    raise ValueError(proxy)
                ipaddress.ip_network(proxy, strict=False)
            except ValueError:
                raise SynedaraError("SYNEDARA_PUBLIC_TRUSTED_PROXIES: private_ranges, or IP addresses and ranges "
                                    f"separated by spaces (such as 10.0.0.0/8 192.0.2.7), got {proxy!r}")
    if settings.get("SYNEDARA_RERANKER_PROVIDER") not in RERANKERS:
        raise SynedaraError(f"SYNEDARA_RERANKER_PROVIDER must be one of {', '.join(RERANKERS)}, "
                            f"got {settings.get('SYNEDARA_RERANKER_PROVIDER')!r}")
    override = settings.get("SYNEDARA_ENGINE_IMAGE_OVERRIDE", "")
    if override and not (IMAGE.match(override) and (":" in override.rsplit("/", 1)[-1] or "@" in override)):
        raise SynedaraError("SYNEDARA_ENGINE_IMAGE_OVERRIDE must be an image with a tag or digest, such as "
                            f"ghcr.io/vectorize-io/hindsight:1.3.0, got {override!r}")
    for key in MINIMUMS:
        if not WHOLE.match(settings.get(key, "")):
            raise SynedaraError(f"{key} must be a whole number, got {settings.get(key)!r}")
    default_bank = settings.get("SYNEDARA_CLIENT_DEFAULT_BANK", "")
    if default_bank and default_bank not in {b["id"] for b in banks}:
        raise SynedaraError(f"SYNEDARA_CLIENT_DEFAULT_BANK: {default_bank!r} is not one of the configured banks")
    if not settings.get("SYNEDARA_CLIENT_SURVEY_REFRESH_COMMITS", "").isdigit():
        raise SynedaraError("SYNEDARA_CLIENT_SURVEY_REFRESH_COMMITS must be a whole number (0 = never re-survey)")
    if settings.get("SYNEDARA_CLIENT_AUTO_INJECT") not in AUTO_INJECT:
        raise SynedaraError(f"SYNEDARA_CLIENT_AUTO_INJECT must be one of {', '.join(AUTO_INJECT)}, "
                            f"got {settings.get('SYNEDARA_CLIENT_AUTO_INJECT')!r}")
    if settings.get("SYNEDARA_RERANKER_BUCKET_BATCHING") not in ("true", "false"):
        raise SynedaraError("SYNEDARA_RERANKER_BUCKET_BATCHING must be true or false, "
                            f"got {settings.get('SYNEDARA_RERANKER_BUCKET_BATCHING')!r}")
    ports = {}
    for key in PORT_KEYS:
        value = settings.get(key, "")
        if not value.isdigit() or not 1 <= int(value) <= 65535:
            raise SynedaraError(f"{key} must be a port number, got {value!r}")
        if value in ports:
            raise SynedaraError(f"{key} and {ports[value]} use the same port {value}")
        ports[value] = key
    for bind, port in extra_lan_ports(settings):
        try:
            ipaddress.ip_address(bind)
        except ValueError:
            raise SynedaraError(f"SYNEDARA_EXTRA_LAN_PORTS: {bind!r} is not an IP address (bind:port)")
        if port in ports:
            raise SynedaraError(f"SYNEDARA_EXTRA_LAN_PORTS: port {port} is already {ports[port]}")
        ports[port] = "SYNEDARA_EXTRA_LAN_PORTS"  # so two equal extra ports are refused too
    if settings.get("SYNEDARA_LAN_URL"):
        _check_url("SYNEDARA_LAN_URL", settings["SYNEDARA_LAN_URL"])
    if settings.get("SYNEDARA_CONSOLE_TLS") not in ("on", "off"):
        raise SynedaraError(f"SYNEDARA_CONSOLE_TLS must be on or off, got {settings.get('SYNEDARA_CONSOLE_TLS')!r}")
    if settings["SYNEDARA_CONSOLE_TLS"] == "on":
        missing = [k for k in ("SYNEDARA_CONSOLE_TLS_CERT", "SYNEDARA_CONSOLE_TLS_KEY") if not settings.get(k)]
        if missing:
            raise SynedaraError(f"SYNEDARA_CONSOLE_TLS=on needs {' and '.join(missing)} (the certificate and key files)")
        try:  # loaded now: a Console restarted on files it cannot load would be out of reach
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(settings["SYNEDARA_CONSOLE_TLS_CERT"],
                                                                   settings["SYNEDARA_CONSOLE_TLS_KEY"])
        except (OSError, ssl.SSLError) as e:
            raise SynedaraError(f"SYNEDARA_CONSOLE_TLS_CERT and _KEY cannot be loaded: {e}")
    if settings.get("SYNEDARA_LLM_PROVIDER"):
        # Upstream lower-cases it in most places but compares `none` exactly (memory_engine.py:2908, config.py:2469)
        # and the openai model-list check compares `openai`: normalised once, here (guide 7.4).
        settings["SYNEDARA_LLM_PROVIDER"] = settings["SYNEDARA_LLM_PROVIDER"].strip().lower()
    if settings["SYNEDARA_AI"] == "on" and not settings.get("SYNEDARA_LLM_PROVIDER"):
        raise SynedaraError("ai=on needs SYNEDARA_LLM_PROVIDER (the customer chooses; there is no default)")
    if settings["SYNEDARA_ACCESS"] == "online":
        missing = [k for k in ONLINE_REQUIRED if not settings.get(k)]
        if missing:
            raise SynedaraError(f"access=online needs: {', '.join(missing)}")
        for key in ("SYNEDARA_MCP_HOSTNAME", "SYNEDARA_AUTH_HOSTNAME"):
            if not HOSTNAME.match(settings[key]):
                raise SynedaraError(f"{key}={settings[key]!r} is not a hostname")
        if settings["SYNEDARA_MCP_HOSTNAME"] == settings["SYNEDARA_AUTH_HOSTNAME"]:
            raise SynedaraError("SYNEDARA_AUTH_HOSTNAME must differ from the MCP hostname (the MCP and auth "
                                "hostnames must differ)")
        trusted = settings.get("SYNEDARA_DCR_TRUSTED_HOSTS", "")
        for host in (trusted.split(",") if trusted.strip() else []):
            if not HOSTNAME.match(host.strip()):
                raise SynedaraError(f"SYNEDARA_DCR_TRUSTED_HOSTS: {host.strip()!r} is not a host name (a comma-separated "
                                    "list of host names, such as claude.ai)")
        _check_url("SYNEDARA_MCP_URL", settings["SYNEDARA_MCP_URL"])
        _check_url("SYNEDARA_AUTH_URL", settings["SYNEDARA_AUTH_URL"])
        _check_url("SYNEDARA_AUTH_ADMIN_URL", settings["SYNEDARA_AUTH_ADMIN_URL"])
        for url_key, host_key in (("SYNEDARA_MCP_URL", "SYNEDARA_MCP_HOSTNAME"), ("SYNEDARA_AUTH_URL", "SYNEDARA_AUTH_HOSTNAME")):
            if urlparse(settings[url_key]).hostname != settings[host_key]:
                raise SynedaraError(f"{url_key} must use the host {settings[host_key]}")
        realm = settings["SYNEDARA_REALM"]
        if realm == "master" or not BANK_ID.match(realm):
            raise SynedaraError(f"SYNEDARA_REALM={realm!r}: not `master` (never public), letters/digits/._-")
        if settings["SYNEDARA_MCP_DEFAULT_BANK"] not in {b["id"] for b in banks}:
            raise SynedaraError("SYNEDARA_MCP_DEFAULT_BANK must be one of the configured banks")
    return settings


def memory_bytes(text):
    """A compose memory amount (MEMORY's form) in bytes."""
    number, unit = re.match(r"^([0-9.]+)([a-z]*)$", text.lower()).groups()
    return float(number) * 1024 ** "bkmgt".index(unit[0] if unit else "b")


def known_settings():
    """Every Synedara setting an operator sets: the documented defaults, and the derived bank list. The image pins
    are reviewed in stack/images.env and never set per install."""
    return set(read_env(STACK / "defaults.env")) | {"SYNEDARA_BANKS"}


def check_known(values, what):
    """Refused before anything is written: a key that is no Synedara setting (dropped silently before), or a
    misspelt one."""
    known = known_settings()
    for key in values:
        if not key.startswith("SYNEDARA_"):
            raise SynedaraError(f"{what} {key}: not a Synedara setting (engine settings go in --engine-setting)")
        if key in read_env(STACK / "images.env"):
            raise SynedaraError(f"{what} {key}: a reviewed pin in stack/images.env, never set per install "
                                "(SYNEDARA_ENGINE_IMAGE_OVERRIDE runs another engine image)")
        if key not in known:
            raise SynedaraError(f"{what}: unknown setting {key} (see docs/settings.md)")


def stack_engine_keys():
    """{HINDSIGHT_API_* key the stack files set: the Synedara setting behind it, or None when fixed}. The stack's
    `environment` wins over engine.env, so a pass-through value for one would be silently ignored."""
    owned = {}
    for name in ("compose.yaml", "compose.ai-on.yaml"):
        for key, value in re.findall(r"^\s+(HINDSIGHT_API_[A-Z0-9_]+):[ \t]*(.*)$", (STACK / name).read_text(), re.M):
            setting = re.match(r"\$\{(SYNEDARA_[A-Z0-9_]+)", value)
            owned[key] = setting.group(1) if setting else None
    return owned


def stack_key_problem(key):
    """Why `key` cannot be a pass-through engine setting, or None."""
    owned = stack_engine_keys()
    if key not in owned:
        return None
    if owned[key]:
        return f"{key} is set by Synedara from {owned[key]}; change that setting instead"
    return f"{key} is fixed by Synedara (stack/compose*.yaml)"


def validate_pass_through(values, prefixes, what):
    for key in values:
        if not key.startswith(prefixes):
            raise SynedaraError(f"{what}: {key} is not an engine setting ({', '.join(prefixes)}*)")
        problem = stack_key_problem(key)
        if problem:
            raise SynedaraError(f"{what}: {problem}")


# --- secrets -----------------------------------------------------------------------------

def new_secret():
    return _secrets.token_urlsafe(32)


def typed_secret_problem(value, *, minimum=1, spaces=True):
    """Why a secret a person types or imports cannot be stored, or None. A secrets file holds one line per value
    and drops edge spaces; `spaces=False` for keys, which travel in headers. The value never appears here."""
    if not value:
        return "It is empty."
    if "\n" in value or "\r" in value:
        return "It must be a single line."
    if value != value.strip():
        return "No spaces at the start or end (a secrets file would drop them)."
    if not spaces and any(ch.isspace() for ch in value):
        return "A key has no spaces."
    if len(value) < minimum:
        return f"It needs at least {minimum} characters."
    return None


def check_webhook(url):
    """A Slack incoming webhook (guide Phase 8). The URL is a credential: no error repeats it."""
    if not url:
        raise SynedaraError("the Slack webhook is empty")
    parsed = urlparse(url)
    if any(c.isspace() for c in url) or parsed.scheme != "https":
        raise SynedaraError("the Slack webhook must be one https:// address")
    if parsed.hostname not in SLACK_HOSTS or not parsed.path.strip("/"):
        raise SynedaraError("the Slack webhook must be an incoming-webhook address on hooks.slack.com (or "
                            "hooks.slack-gov.com), as Slack shows it when the webhook is created")


def complete_secrets(existing, imported, access):
    """Keep existing values, take imported ones (guide §6.1), generate the rest. Webhook signing
    secrets (SYNEDARA_WEBHOOK_SECRET_*, named by the banks file) and the Slack webhook for LLM alerts are only
    ever imported."""
    keys = SECRET_KEYS_ALWAYS + (SECRET_KEYS_ONLINE if access == "online" else ())
    webhook = {k for k in imported if k.startswith(WEBHOOK_SECRET_PREFIX) and len(k) > len(WEBHOOK_SECRET_PREFIX)}
    unknown = set(imported) - set(SECRET_KEYS_ALWAYS + SECRET_KEYS_ONLINE) - webhook - {WEBHOOK_KEY}
    if unknown:
        raise SynedaraError(f"unknown secret keys in the import: {', '.join(sorted(unknown))}")
    if imported.get(WEBHOOK_KEY):
        check_webhook(imported[WEBHOOK_KEY])
        webhook.add(WEBHOOK_KEY)
    for key in SECRET_KEYS_ALWAYS:  # the client keys of an install being moved, the admin UI key
        problem = imported.get(key) and typed_secret_problem(imported[key], spaces=False)
        if problem:
            raise SynedaraError(f"imported {key}: {problem}")
    result = {**existing, **{k: imported[k] for k in webhook if imported[k]}}
    for key in keys:
        if imported.get(key):
            result[key] = imported[key]
        elif not result.get(key):
            result[key] = "synedara-admin" if key == "SYNEDARA_KC_ADMIN_USER" else new_secret()
    return result
