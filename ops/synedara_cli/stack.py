"""The compose invocation of an install: files, profiles, env files, process env."""
import json
import os
import string
import time

from . import instructions, llm
from .settings import REPO, STACK, extra_lan_ports
from .util import SynedaraError, from_console, write_text_atomic

ENGINE = "synedara-engine"
EMBEDDINGS = "synedara-embeddings"
AUTH = "synedara-auth"
GATEWAY = "synedara-gateway"
MCP = "synedara-mcp"


def banks_set(settings):
    """Compose needs SYNEDARA_BANKS (stack/compose.yaml); it is empty until the install pipeline saves banks."""
    return bool(settings.get("SYNEDARA_BANKS", "").strip())


def setup_missing(install):
    """Why no stack command can run without banks, and the next step."""
    if install.state().get("bare"):
        from synedara_console import service
        return (f"the setup is not finished: no banks are set yet. Open the Synedara Console at "
                f"{service.address(install)}, sign in and finish the setup wizard")
    return (f"no banks are set in {install.settings_file} (SYNEDARA_BANKS): set them with "
            "`synedara configure --bank ID=MISSION` or on the Synedara Console's Banks page")


class Stack:
    def __init__(self, install, runner):
        self.install = install
        self.runner = runner

    def files(self, settings):
        files = ["-f", str(STACK / "compose.yaml")]
        if settings["SYNEDARA_AI"] == "on":
            files += ["-f", str(STACK / "compose.ai-on.yaml")]
            if llm.mounts(self.install, settings):
                files += ["-f", str(self.install.rendered / "compose.codex.yaml")]
        if settings["SYNEDARA_ACCESS"] == "online":
            files += ["-f", str(STACK / "compose.online.yaml"), "--profile", "online"]
        if extra_lan_ports(settings):
            files += ["-f", str(self.install.rendered / "compose.ports.yaml")]
        return files

    def base_command(self, settings):
        return [
            "docker", "compose", "--project-directory", str(STACK),
            "--env-file", str(STACK / "images.env"), "--env-file", str(STACK / "defaults.env"),
            "--env-file", str(self.install.settings_file), "--env-file", str(self.install.secrets_file),
            *self.files(settings),
        ]

    def env(self, engine_image=None):
        """Process env for compose. Shell values win over --env-file values, so only the
        runtime location, the operator's uid, the checkout's pins (a copy in an older settings.env never wins)
        and an explicit engine image are set here."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("SYNEDARA_")}
        env.update(self.install.pins())
        env.update(SYNEDARA_RUNTIME_DIR=str(self.install.runtime), SYNEDARA_UID=str(os.getuid()),
                   SYNEDARA_GID=str(os.getgid()))
        if engine_image:
            env["SYNEDARA_ENGINE_IMAGE_OVERRIDE"] = engine_image
        return env

    def compose(self, settings, *args, engine_image=None, check=True, capture=True, timeout=1800):
        if not banks_set(settings):
            raise SynedaraError(setup_missing(self.install))
        return self.runner.run([*self.base_command(settings), *args], env=self.env(engine_image),
                               check=check, capture=capture, timeout=timeout, cwd=str(REPO))

    def config(self, settings):
        return json.loads(self.compose(settings, "config", "--format", "json").stdout)

    def config_hashes(self, settings):
        """{service: hash} of the rendered configuration, as compose labels running containers."""
        out = self.compose(settings, "config", "--hash", "*").stdout
        return dict(line.split(None, 1) for line in out.splitlines() if line.strip())

    # --- rendering ----------------------------------------------------------------------
    def check_render(self, settings, llm_env=None, codex_keys=None):
        """What render refuses, checked without writing anything (also for configure --preview, with the
        LLM file and Codex logins the change would leave)."""
        llm_env = self.install.llm_env_file.exists() if llm_env is None else llm_env
        if settings["SYNEDARA_AI"] == "on" and not llm_env:
            raise SynedaraError(
                "AI is on, but no LLM is set up (model and credentials): set it in the AI and models step or page"
                if from_console() else
                f"ai=on needs {self.install.llm_env_file} (model and credentials); "
                "give credentials with --llm-env FILE and other LLM settings with --llm-setting KEY=VALUE")
        extra_lan_ports(settings)
        if settings["SYNEDARA_ACCESS"] == "online":
            self.agentgateway_config(settings)
        if settings["SYNEDARA_AI"] == "on":
            llm.check_codex_login(settings, self.install.state().get("codex_logins", []) if codex_keys is None
                                  else codex_keys)

    def agentgateway_config(self, settings):
        template = (REPO / "gateway" / "agentgateway.yaml.tmpl").read_text()
        try:
            return string.Template(template).substitute(settings)
        except KeyError as e:
            raise SynedaraError(f"agentgateway template needs setting {e}")

    def render(self, settings, secrets):
        """Files the stack mounts from the runtime directory (mode 0600)."""
        rendered = self.install.rendered
        rendered.mkdir(parents=True, exist_ok=True)
        os.chmod(rendered, 0o700)
        if not self.install.engine_env_file.exists():
            write_text_atomic(self.install.engine_env_file,
                              "# Further engine settings, passed through unchanged (guide §6.8).\n")
        self.check_render(settings)
        ports = extra_lan_ports(settings)
        if ports:
            lines = ["# Rendered by synedara from SYNEDARA_EXTRA_LAN_PORTS (guide §6.6).", "services:",
                     "  gateway:", "    ports:"]
            lines += [f'      - "{bind}:{port}:8080"' for bind, port in ports]
            write_text_atomic(rendered / "compose.ports.yaml", "\n".join(lines) + "\n")
        else:
            (rendered / "compose.ports.yaml").unlink(missing_ok=True)
        instructions.render(self.install, settings, secrets)
        if settings["SYNEDARA_ACCESS"] == "online":
            write_text_atomic(rendered / "agentgateway.yaml", self.agentgateway_config(settings))
            write_text_atomic(rendered / "mcp-token", secrets["SYNEDARA_MCP_TOKEN"])
        mounts = llm.mounts(self.install, settings) if settings["SYNEDARA_AI"] == "on" else []
        if mounts:
            # Writable: the engine rotates each login's refresh token in place (guide §6.3).
            lines = ["# Rendered by synedara from the imported Codex logins (guide 6.2).", "services:",
                     "  engine:", "    volumes:"]
            lines += [f'      - "{host}:{container}"' for host, container in mounts]
            write_text_atomic(rendered / "compose.codex.yaml", "\n".join(lines) + "\n")
        else:
            (rendered / "compose.codex.yaml").unlink(missing_ok=True)

    # --- containers ---------------------------------------------------------------------
    def inspect(self, container):
        result = self.runner.run(["docker", "inspect", container], check=False)
        if result.returncode != 0:
            return None
        return json.loads(result.stdout)[0]

    def wait_healthy(self, container, timeout=600, interval=5, sleep=time.sleep):
        deadline = time.monotonic() + timeout
        status = "missing"
        while time.monotonic() < deadline:
            data = self.inspect(container)
            if data:
                state = data.get("State", {})
                status = state.get("Health", {}).get("Status") or state.get("Status", "unknown")
                if status == "healthy":
                    return
                if state.get("Status") in ("exited", "dead"):
                    break
            sleep(interval)
        logs = self.runner.run(["docker", "logs", "--tail", "40", container], check=False)
        raise SynedaraError(f"{container} did not become healthy (last status: {status}). Last log lines:\n"
                            f"{(logs.stdout or '') + (logs.stderr or '')}".rstrip())

    def wait_serving(self, timeout=900):
        """The engine, then the gateway clients and this CLI reach it through: compose starts the gateway only once
        the engine is healthy, so a request right after the engine's health can find nothing listening yet."""
        self.wait_healthy(ENGINE, timeout=timeout)
        self.wait_healthy(GATEWAY, timeout=300)

    def exec(self, container, args, env=None, secret_env=None, check=True, timeout=600):
        """`env` values go on the command line; `secret_env` values never do: `docker exec -e KEY`
        takes them from the docker CLI's own environment, so they never appear in a process list."""
        cmd = ["docker", "exec"]
        for key, value in (env or {}).items():
            cmd += ["-e", f"{key}={value}"]
        process_env = None
        if secret_env:
            process_env = {**os.environ, **secret_env}
            for key in secret_env:
                cmd += ["-e", key]
        return self.runner.run([*cmd, container, *args], check=check, timeout=timeout, env=process_env)
