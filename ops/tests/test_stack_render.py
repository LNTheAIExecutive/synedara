"""Phase 3 acceptance: `docker compose config` for all four ai x access combinations.

Renders the stack from the checkout with throwaway test settings (test bank ids,
hostnames under .test, fake secrets) in a temporary runtime directory, and checks
the rendered engine environment against guide §1 and §4 exactly. Needs the docker
CLI with the compose plugin; no daemon and no image pull.
"""
import json
import os
import re
import shutil
import string
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STACK = ROOT / "stack"

TEST_SETTINGS = {
    "SYNEDARA_BANKS": "test-a,test-b",
    "SYNEDARA_MCP_HOSTNAME": "mcp.synedara.test",
    "SYNEDARA_AUTH_HOSTNAME": "auth.synedara.test",
    "SYNEDARA_MCP_URL": "https://mcp.synedara.test",
    "SYNEDARA_AUTH_URL": "https://auth.synedara.test",
    "SYNEDARA_AUTH_ADMIN_URL": "http://localhost:8752",
    "SYNEDARA_MCP_DEFAULT_BANK": "test-a",
    "SYNEDARA_LLM_PROVIDER": "test-provider",
}
TEST_SECRETS = {
    "SYNEDARA_TENANT_API_KEY": "test-tenant-key",
    "SYNEDARA_MCP_TOKEN": "test-mcp-token",
    "SYNEDARA_ADMIN_UI_KEY": "test-ui-key",
    "SYNEDARA_KC_ADMIN_USER": "test-admin",
    "SYNEDARA_KC_ADMIN_PASSWORD": "test-kc-password",
    "SYNEDARA_MCP_OAUTH_USER_PASSWORD": "test-user-password",
}
TEST_LLM = {"HINDSIGHT_API_LLM_MODEL": "test-model", "HINDSIGHT_API_LLM_API_KEY": "test-llm-key"}


def read_env(path):
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key] = value
    return values


def strip_comments(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def write_env(path, values):
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))


PINS = read_env(STACK / "images.env")

# Guide §1 (ai=off) and §4 (engine defaults), as rendered.
ENGINE_ENV_AI_OFF = {
    "HINDSIGHT_API_TENANT_EXTENSION": "hindsight_api.extensions.builtin.tenant:ApiKeyTenantExtension",
    "HINDSIGHT_API_TENANT_API_KEY": TEST_SECRETS["SYNEDARA_TENANT_API_KEY"],
    "HINDSIGHT_API_MCP_AUTH_TOKEN": TEST_SECRETS["SYNEDARA_MCP_TOKEN"],
    "HINDSIGHT_CP_ACCESS_KEY": TEST_SECRETS["SYNEDARA_ADMIN_UI_KEY"],
    "HINDSIGHT_CP_DATAPLANE_API_KEY": TEST_SECRETS["SYNEDARA_TENANT_API_KEY"],
    "HINDSIGHT_API_OPERATION_VALIDATOR_EXTENSION": "bank_allowlist:BankAllowlistValidator",
    "HINDSIGHT_API_OPERATION_VALIDATOR_ALLOWED_BANKS": "test-a,test-b",
    "PYTHONPATH": "/opt/hindsight-ext",
    "HINDSIGHT_API_LLM_PROVIDER": "none",
    "HINDSIGHT_API_EMBEDDINGS_PROVIDER": "openai",
    "HINDSIGHT_API_EMBEDDINGS_OPENAI_BASE_URL": "http://embeddings:11434/v1",
    "HINDSIGHT_API_EMBEDDINGS_OPENAI_MODEL": "nomic-embed-text",
    "HINDSIGHT_API_EMBEDDINGS_OPENAI_DIMENSIONS": "768",
    "HINDSIGHT_API_EMBEDDINGS_OPENAI_API_KEY": "synedara-embeddings",
    "HINDSIGHT_API_RERANKER_PROVIDER": "local",
    "HINDSIGHT_API_RETAIN_WALL_TIMEOUT": "10800",
    "HINDSIGHT_API_WORKER_ID": "synedara-engine-worker-0",
    "HINDSIGHT_API_ENABLE_KB": "false",
    "OMP_NUM_THREADS": "16",
    "MKL_NUM_THREADS": "16",
    "HINDSIGHT_API_RERANKER_MAX_CANDIDATES_LOW": "100",
    "HINDSIGHT_API_RERANKER_LOCAL_BUCKET_BATCHING": "true",
}
ENGINE_ENV_AI_ON = {
    **ENGINE_ENV_AI_OFF,
    "HINDSIGHT_API_LLM_PROVIDER": "test-provider",
    "HINDSIGHT_API_MENTAL_MODEL_MIN_REFRESH_INTERVAL_SECONDS": "21600",
    "HINDSIGHT_API_REFLECT_MAX_ITERATIONS": "6",
    "HINDSIGHT_API_REFLECT_WALL_TIMEOUT": "900",
    **TEST_LLM,
}


@unittest.skipUnless(shutil.which("docker"), "docker CLI not installed")
class StackRenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name)
        write_env(self.runtime / "settings.env", TEST_SETTINGS)
        write_env(self.runtime / "secrets.env", TEST_SECRETS)
        write_env(self.runtime / "engine-llm.env", TEST_LLM)
        for name in ("settings.env", "secrets.env", "engine-llm.env"):
            os.chmod(self.runtime / name, 0o600)

    def tearDown(self):
        self.tmp.cleanup()

    def render(self, ai, access, extra_settings=None):
        if extra_settings:
            write_env(self.runtime / "settings.env", {**TEST_SETTINGS, **extra_settings})
        files = ["-f", "stack/compose.yaml"]
        if ai == "on":
            files += ["-f", "stack/compose.ai-on.yaml"]
        if access == "online":
            files += ["-f", "stack/compose.online.yaml", "--profile", "online"]
        cmd = [
            "docker", "compose", "--project-directory", "stack",
            "--env-file", "stack/images.env", "--env-file", "stack/defaults.env",
            "--env-file", str(self.runtime / "settings.env"), "--env-file", str(self.runtime / "secrets.env"),
            *files, "config", "--format", "json",
        ]
        env = dict(os.environ, SYNEDARA_RUNTIME_DIR=str(self.runtime), SYNEDARA_UID="1000", SYNEDARA_GID="1000")
        for key in list(env):
            if key.startswith("SYNEDARA_") and key not in ("SYNEDARA_RUNTIME_DIR", "SYNEDARA_UID", "SYNEDARA_GID"):
                del env[key]
        result = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        return result

    def config(self, ai, access, extra_settings=None):
        result = self.render(ai, access, extra_settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_four_combinations(self):
        for ai in ("off", "on"):
            for access in ("local", "online"):
                with self.subTest(ai=ai, access=access):
                    cfg = self.config(ai, access)
                    services = cfg["services"]
                    expected = {"gateway", "engine", "embeddings"} | ({"auth", "mcp"} if access == "online" else set())
                    self.assertEqual(set(services), expected)
                    self.assertEqual(services["engine"]["environment"],
                                     ENGINE_ENV_AI_ON if ai == "on" else ENGINE_ENV_AI_OFF)
                    self.check_topology(cfg, access)

    def test_watchtower_opt_out_on_every_service(self):
        for ai in ("off", "on"):
            for access in ("local", "online"):
                with self.subTest(ai=ai, access=access):
                    for name, svc in self.config(ai, access)["services"].items():
                        self.assertEqual(svc.get("labels"), {"com.centurylinklabs.watchtower.enable": "false"}, name)

    def test_engine_worker_id_and_health_timings_are_settings(self):
        engine = self.config("off", "local")["services"]["engine"]
        self.assertEqual(engine["environment"]["HINDSIGHT_API_WORKER_ID"], "synedara-engine-worker-0")
        self.assertEqual((engine["healthcheck"]["interval"], engine["healthcheck"]["retries"],
                          engine["healthcheck"]["start_period"]), ("30s", 3, "3m0s"))
        engine = self.config("off", "local", {"SYNEDARA_ENGINE_WORKER_ID": "synedara-test-worker-1",
                                              "SYNEDARA_ENGINE_HEALTH_INTERVAL": "1m",
                                              "SYNEDARA_ENGINE_HEALTH_RETRIES": "10",
                                              "SYNEDARA_ENGINE_HEALTH_START_PERIOD": "30m"})["services"]["engine"]
        self.assertEqual(engine["environment"]["HINDSIGHT_API_WORKER_ID"], "synedara-test-worker-1")
        self.assertEqual((engine["healthcheck"]["interval"], engine["healthcheck"]["retries"],
                          engine["healthcheck"]["start_period"]), ("1m0s", 10, "30m0s"))

    def test_reranker_threads_are_a_setting(self):
        """The best reranker thread count depends on the host (11.2 s on 8 threads and 7.7 s on 16 for 300
        candidates on one host; 8 beat 12 and 30 on another), so it is a setting; the default is the engine's 16."""
        env = self.config("off", "local", {"SYNEDARA_ENGINE_THREADS": "12"})["services"]["engine"]["environment"]
        self.assertEqual((env["OMP_NUM_THREADS"], env["MKL_NUM_THREADS"]), ("12", "12"))

    def test_recall_and_reflect_tuning_are_settings(self):
        env = self.config("on", "local", {"SYNEDARA_RERANKER_CANDIDATES_LOW": "50",
                                          "SYNEDARA_RERANKER_BUCKET_BATCHING": "false",
                                          "SYNEDARA_REFLECT_MAX_ITERATIONS": "10",
                                          "SYNEDARA_REFLECT_WALL_TIMEOUT": "0"})["services"]["engine"]["environment"]
        self.assertEqual((env["HINDSIGHT_API_RERANKER_MAX_CANDIDATES_LOW"],
                          env["HINDSIGHT_API_RERANKER_LOCAL_BUCKET_BATCHING"],
                          env["HINDSIGHT_API_REFLECT_MAX_ITERATIONS"], env["HINDSIGHT_API_REFLECT_WALL_TIMEOUT"]),
                         ("50", "false", "10", "0"))

    def test_every_health_check_timing_is_a_setting(self):
        def timings(services, name):
            check = services[name]["healthcheck"]
            return check["interval"], check["retries"], check["start_period"]
        services = self.config("off", "online")["services"]
        # the defaults are the values the health checks had before they became settings
        self.assertEqual(timings(services, "gateway"), ("30s", 3, "20s"))
        self.assertEqual(timings(services, "embeddings"), ("30s", 3, "20s"))
        self.assertEqual(timings(services, "auth"), ("30s", 5, "2m0s"))
        extra = {}
        for service in ("GATEWAY", "EMBEDDINGS", "AUTH"):
            extra.update({f"SYNEDARA_{service}_HEALTH_INTERVAL": "1m", f"SYNEDARA_{service}_HEALTH_RETRIES": "7",
                          f"SYNEDARA_{service}_HEALTH_START_PERIOD": "5m"})
        services = self.config("off", "online", extra)["services"]
        for name in ("gateway", "embeddings", "auth"):
            self.assertEqual(timings(services, name), ("1m0s", 7, "5m0s"), name)

    def check_topology(self, cfg, access):
        services = cfg["services"]
        self.assertEqual(cfg["name"], "synedara")
        self.assertEqual(set(cfg["networks"]), {"synedara-net"})
        self.assertEqual(cfg["networks"]["synedara-net"]["name"], "synedara-net")
        volumes = {"synedara_engine_data", "synedara_embeddings_data"} | (
            {"synedara_auth_data"} if access == "online" else set())
        self.assertEqual({v["name"] for v in cfg["volumes"].values()}, volumes)
        for name, svc in services.items():
            self.assertEqual(svc["container_name"], f"synedara-{name}")
            if name != "gateway":
                self.assertNotIn("ports", svc, f"{name} must never be published")
        ports = {(p["host_ip"], p["published"], p["target"]) for p in services["gateway"]["ports"]}
        lan = {("0.0.0.0", "8750", 8080)}
        online = {("127.0.0.1", "8751", 8081), ("0.0.0.0", "8752", 8082)}
        self.assertEqual(ports, lan | online if access == "online" else lan)
        caddyfile = "Caddyfile.online" if access == "online" else "Caddyfile.local"
        self.assertIn(f"/etc/caddy/{caddyfile}", services["gateway"]["command"])
        engine = services["engine"]
        self.assertEqual(engine["image"], PINS["SYNEDARA_ENGINE_IMAGE_PIN"])
        self.assertEqual(engine["shm_size"], str(2 * 1024**3))
        self.assertEqual(engine["healthcheck"]["start_period"], "3m0s")
        self.assertEqual(engine["stop_grace_period"], "1m15s")  # upstream drains up to 60 s on stop (v1.3.0)
        self.assertIn("/home/hindsight/.pg0", {v["target"] for v in engine["volumes"]})
        ext = next(v for v in engine["volumes"] if v["target"] == "/opt/hindsight-ext")
        self.assertTrue(ext["read_only"])
        self.assertEqual(services["gateway"]["image"], PINS["SYNEDARA_GATEWAY_IMAGE"])
        self.assertEqual(services["embeddings"]["image"], PINS["SYNEDARA_EMBEDDINGS_IMAGE"])
        for svc in services.values():
            self.assertRegex(svc["image"], r"@sha256:[0-9a-f]{64}$")
        if access == "online":
            self.assertEqual(services["auth"]["image"], PINS["SYNEDARA_AUTH_IMAGE"])
            self.assertEqual(services["mcp"]["image"], PINS["SYNEDARA_MCP_IMAGE"])
            self.assertEqual(services["mcp"]["user"], "1000:1000")
            self.assertEqual(services["auth"]["command"], ["start-dev"])
            self.assertEqual(services["auth"]["environment"]["KC_HOSTNAME"], "https://auth.synedara.test")
            self.assertEqual(services["auth"]["environment"]["KC_HOSTNAME_ADMIN"], "http://localhost:8752")

    def test_engine_image_override(self):
        image = "registry.synedara.test/engine@sha256:" + "0" * 64
        cfg = self.config("off", "local", {"SYNEDARA_ENGINE_IMAGE_OVERRIDE": image})
        self.assertEqual(cfg["services"]["engine"]["image"], image)

    def test_empty_banks_refused(self):
        result = self.render("off", "local", {"SYNEDARA_BANKS": ""})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("banks must not be empty", result.stderr)

    def test_online_requires_public_urls(self):
        result = self.render("off", "online", {"SYNEDARA_AUTH_URL": ""})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SYNEDARA_AUTH_URL", result.stderr)

    def test_pass_through_cannot_override_product_defaults(self):
        write_env(self.runtime / "engine.env", {
            "HINDSIGHT_API_LLM_OUTPUT_LANGUAGE": "English",
            "HINDSIGHT_API_WORKER_ID": "something-else",
            "HINDSIGHT_API_ENABLE_KB": "true",
        })
        env = self.config("off", "local")["services"]["engine"]["environment"]
        self.assertEqual(env["HINDSIGHT_API_LLM_OUTPUT_LANGUAGE"], "English")
        self.assertEqual(env["HINDSIGHT_API_WORKER_ID"], "synedara-engine-worker-0")
        self.assertEqual(env["HINDSIGHT_API_ENABLE_KB"], "false")


class TemplateTest(unittest.TestCase):
    def test_agentgateway_placeholders_are_settings(self):
        template = (ROOT / "gateway/agentgateway.yaml.tmpl").read_text()
        names = {m.group(1) for m in re.finditer(r"\$\{([A-Z0-9_]+)\}", strip_comments(template))}
        defaults = read_env(STACK / "defaults.env")
        self.assertTrue(names)
        self.assertEqual(sorted(names - set(defaults)), [], "placeholders without a setting")
        rendered = string.Template(template).substitute({**defaults, **TEST_SETTINGS})
        self.assertNotIn("${", rendered)
        self.assertIn("issuer: https://auth.synedara.test/realms/synedara", rendered)
        self.assertNotIn(TEST_SECRETS["SYNEDARA_MCP_TOKEN"], rendered)

    def test_web_assistants_are_told_the_one_scope_to_request(self):
        """Without scopes_supported a web assistant requests every scope Keycloak lists (openid,
        service_account, ...), and the realm's registration policy refuses the registration."""
        template = (ROOT / "gateway/agentgateway.yaml.tmpl").read_text()
        realm = (ROOT / "ops/synedara_cli/realm.py").read_text()
        scope = re.search(r'^SCOPE = "([^"]+)"', realm, re.M).group(1)
        self.assertIn(f"scopesSupported:\n            - {scope}\n", strip_comments(template))

    def test_caddy_placeholders_reach_the_gateway(self):
        names = set()
        for path in (ROOT / "gateway").glob("*.caddy"):
            names |= set(re.findall(r"\{\$([A-Z0-9_]+)\}", strip_comments(path.read_text())))
        for path in (ROOT / "gateway").glob("Caddyfile.*"):
            names |= set(re.findall(r"\{\$([A-Z0-9_]+)\}", strip_comments(path.read_text())))
        self.assertTrue(names)
        compose = (STACK / "compose.yaml").read_text() + (STACK / "compose.online.yaml").read_text()
        for name in names:
            self.assertTrue(f"      {name}: ${{{name}:?" in compose, f"{name} is not passed to the gateway")

    def test_modelfile_placeholders(self):
        template = strip_comments((ROOT / "embeddings/Modelfile.tmpl").read_text())
        self.assertEqual(set(re.findall(r"\$\{([A-Z0-9_]+)\}", template)),
                         {"SYNEDARA_EMBEDDINGS_MODEL", "SYNEDARA_EMBEDDINGS_CPUS"})


class WaitServingTest(unittest.TestCase):
    def test_the_engine_with_its_own_timeout_then_the_gateway(self):
        from unittest import mock
        from synedara_cli.stack import ENGINE, GATEWAY, Stack
        with mock.patch.object(Stack, "wait_healthy") as wait:
            Stack(None, None).wait_serving(timeout=1800)  # a migration's long start never runs on the gateway's
        self.assertEqual(wait.call_args_list, [mock.call(ENGINE, timeout=1800), mock.call(GATEWAY, timeout=300)])


if __name__ == "__main__":
    unittest.main()


class ConsoleWordingTest(unittest.TestCase):
    """SYN-41 AC-3: an error met in a run from the Console names the Console's way, never a CLI flag."""

    def test_ai_on_without_llm_settings(self):
        from synedara_cli import util
        from synedara_cli.settings import Install
        from synedara_cli.stack import Stack
        with tempfile.TemporaryDirectory() as tmp:
            stack = Stack(Install(Path(tmp)), None)
            settings = {"SYNEDARA_AI": "on", "SYNEDARA_ACCESS": "local"}
            with self.assertRaises(util.SynedaraError) as e:
                stack.check_render(settings, llm_env=False)
            self.assertIn("--llm-env", str(e.exception))  # the command line's own words
            util.set_session(util.Session())
            try:
                with self.assertRaises(util.SynedaraError) as e:
                    stack.check_render(settings, llm_env=False)
            finally:
                util.set_session(None)
            self.assertNotIn("--", str(e.exception))
            self.assertIn("AI and models", str(e.exception))
