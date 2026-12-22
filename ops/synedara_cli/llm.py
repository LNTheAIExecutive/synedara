"""LLM logins from files (guide Phase 6.2): Codex login directories for the primary LLM and failover members.

Upstream reads a Codex login from `<home>/auth.json` (engine/providers/codex_auth.py:70-90) and rotates
its refresh token in place: a temp file in the same directory, then os.replace (codex_auth.py:283-317).
So each login lives in its own directory, writable by the engine user, mounted into the engine:

  --codex-login DIR            primary LLM    <runtime>/llm/codex      HINDSIGHT_API_LLM_CODEX_HOME
  --codex-login N=DIR          member N       <runtime>/llm/codex-N    HINDSIGHT_API_LLM_N_CODEX_HOME
  --codex-login RETAIN_N=DIR   member N of an operation chain (RETAIN, REFLECT, CONSOLIDATION,
                               MENTAL_MODEL_REFRESH)                    HINDSIGHT_API_RETAIN_LLM_N_CODEX_HOME

(config.py:909 and the member parser, config.py:3149-3203, at v1.3.0.) Only auth.json is copied: it is
the one file the engine reads; a login directory's sessions and history stay where they are.
"""
import json
import os
import re
import shutil
from pathlib import Path

from .util import SynedaraError

ENGINE_UID = 1000          # the image's `hindsight` user (guide §6.3)
CONTAINER_HOME = "/home/hindsight"
OPERATIONS = ("RETAIN", "REFLECT", "CONSOLIDATION", "MENTAL_MODEL_REFRESH")
MEMBER = re.compile(rf"^(?:({'|'.join(OPERATIONS)})_)?([1-9][0-9]*)$")


def parse_login(spec):
    """`DIR`, `N=DIR` or `OP_N=DIR` -> (key, source dir). Key "" is the primary LLM."""
    key, sep, path = spec.partition("=")
    if not sep or os.sep in key or not MEMBER.match(key):
        # A plain directory (it may contain "=" only after a path separator).
        key, path = "", spec
    if not path:
        raise SynedaraError(f"--codex-login {spec!r}: expected DIR, N=DIR or OP_N=DIR")
    return key, Path(path).expanduser()


def login_name(key):
    return "codex" if not key else f"codex-{key.lower().replace('_', '-')}"


def container_path(key):
    return f"{CONTAINER_HOME}/.synedara-{login_name(key)}"


def env_key(key):
    if not key:
        return "HINDSIGHT_API_LLM_CODEX_HOME"
    op, n = MEMBER.match(key).groups()
    return f"HINDSIGHT_API_{op + '_' if op else ''}LLM_{n}_CODEX_HOME"


def check_auth(text, where):
    """A Codex login's auth.json: JSON holding tokens (what `codex login` writes)."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise SynedaraError(f"{where}: cannot read auth.json ({e}); expected a Codex login (`codex login` writes it)")
    if not isinstance(data, dict) or not data.get("tokens"):
        raise SynedaraError(f"{where}: auth.json holds no tokens; log in with `codex login` first")


def read_auth(source):
    auth = source / "auth.json"
    try:
        text = auth.read_text()
    except OSError as e:
        raise SynedaraError(f"--codex-login {source}: cannot read auth.json ({e}); expected a Codex login "
                            "directory (`codex login` writes it)")
    check_auth(text, f"--codex-login {source}")
    return auth.read_bytes()


class Placer:
    """Puts files under <runtime>/llm owned by the engine user, mode 0600 (directories 0700). Without
    root and as another uid than the engine's, ownership is changed by a short root container."""

    def __init__(self, runner, image):
        self.runner = runner
        self.image = image

    def as_root(self, directory, *command):
        self.runner.run(["docker", "run", "--rm", "--network", "none", "--user", "0:0", "--entrypoint", command[0],
                         "-v", f"{directory}:/target", self.image, *command[1:]], timeout=600)

    def own(self, path):
        uid = os.geteuid()
        if uid == ENGINE_UID:
            return
        if uid == 0:
            for root, dirs, files in os.walk(path):
                for name in [root, *(os.path.join(root, f) for f in files)]:
                    os.chown(name, ENGINE_UID, ENGINE_UID)
            return
        self.as_root(path, "chown", "-R", f"{ENGINE_UID}:{ENGINE_UID}", "/target")

    def remove(self, path):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
        except PermissionError:
            self.as_root(path.parent, "rm", "-rf", f"/target/{path.name}")

    def place(self, dest, files):
        """Replace directory `dest` with one holding `files` ({name: bytes})."""
        staging = dest.parent / f".{dest.name}.new"
        old = dest.parent / f".{dest.name}.old"
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(dest.parent, 0o700)
        self.remove(staging)
        self.remove(old)
        staging.mkdir(mode=0o700)
        os.chmod(staging, 0o700)
        for name, data in files.items():
            fd = os.open(staging / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
        self.own(staging)
        if dest.exists():
            os.rename(dest, old)
        os.rename(staging, dest)
        self.remove(old)


def read_logins(specs):
    """[(key, auth.json bytes)] for every --codex-login, all read and checked before anything is written."""
    logins = [parse_login(spec) for spec in specs or []]
    keys = [key for key, _ in logins]
    if len(set(keys)) != len(keys):
        raise SynedaraError("--codex-login: the same LLM is given twice")
    return [(key, read_auth(source)) for key, source in logins]


def logins_of(env_keys, known):
    """The login keys (of `known`) whose CODEX_HOME setting is among `env_keys`."""
    return [key for key in known if env_key(key) in set(env_keys)]


def remove_logins(install, runner, image, keys):
    placer = Placer(runner, image)
    for key in keys:
        placer.remove(install.runtime / "llm" / login_name(key))
    install.save_state(codex_logins=sorted(set(install.state().get("codex_logins", [])) - set(keys)))


def place_logins(install, runner, image, logins):
    """Copy each login into its directory; return the engine settings pointing at the mounted copies."""
    placer = Placer(runner, image)
    settings = {}
    for key, data in logins:
        placer.place(install.runtime / "llm" / login_name(key), {"auth.json": data})
        settings[env_key(key)] = container_path(key)
    if logins:
        known = set(install.state().get("codex_logins", []))
        install.save_state(codex_logins=sorted(known | {key for key, _ in logins}))
    return settings


def check_codex_login(settings, keys):
    if settings.get("SYNEDARA_LLM_PROVIDER") == "openai-codex" and "" not in keys:
        raise SynedaraError("SYNEDARA_LLM_PROVIDER=openai-codex needs a Codex login: give it with "
                            "--codex-login DIR (a directory holding the auth.json `codex login` wrote)")


def mounts(install, settings):
    """(host dir, container dir) of every imported Codex login, mounted writable at ai=on."""
    keys = install.state().get("codex_logins", [])
    check_codex_login(settings, keys)
    return [(install.runtime / "llm" / login_name(k), container_path(k)) for k in sorted(keys)]
