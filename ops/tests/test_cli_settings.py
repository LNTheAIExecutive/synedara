"""Settings, banks and secrets validation; env files and their permissions."""
import os
import stat
import tempfile
import unittest
from pathlib import Path

from synedara_cli.settings import Install, complete_secrets, local_api_url, validate, validate_pass_through
from synedara_cli.util import SynedaraError, read_env, write_env

BANKS = [{"id": "test-a", "mission": "first"}, {"id": "test-b", "mission": ""}]
ONLINE = {
    "SYNEDARA_ACCESS": "online", "SYNEDARA_MCP_HOSTNAME": "mcp.synedara.test",
    "SYNEDARA_AUTH_HOSTNAME": "auth.synedara.test", "SYNEDARA_MCP_URL": "https://mcp.synedara.test",
    "SYNEDARA_AUTH_URL": "https://auth.synedara.test", "SYNEDARA_AUTH_ADMIN_URL": "http://localhost:8752",
    "SYNEDARA_MCP_DEFAULT_BANK": "test-a",
}


def base():
    install = Install(tempfile.mkdtemp())
    return {**install.pins(), **install.defaults()}


class ValidateTest(unittest.TestCase):
    def test_defaults_with_banks_are_valid(self):
        settings = validate(base(), BANKS)
        self.assertEqual(settings["SYNEDARA_BANKS"], "test-a,test-b")

    def assertRefused(self, settings, banks, text):
        with self.assertRaises(SynedaraError) as e:
            validate(settings, banks)
        self.assertIn(text, str(e.exception))

    def test_empty_banks_refused(self):
        self.assertRefused(base(), [], "banks must not be empty")

    def test_bad_and_duplicate_bank_ids(self):
        self.assertRefused(base(), [{"id": "a/b", "mission": ""}], "invalid bank id")
        self.assertRefused(base(), [{"id": "x", "mission": ""}, {"id": "x", "mission": ""}], "listed twice")

    def test_modes_and_ports(self):
        self.assertRefused({**base(), "SYNEDARA_AI": "maybe"}, BANKS, "SYNEDARA_AI")
        self.assertRefused({**base(), "SYNEDARA_ACCESS": "public"}, BANKS, "SYNEDARA_ACCESS")
        self.assertRefused({**base(), "SYNEDARA_LAN_PORT": "8751"}, BANKS, "same port")
        self.assertRefused({**base(), "SYNEDARA_LAN_PORT": "99999"}, BANKS, "port number")

    def test_ai_on_needs_a_provider(self):
        self.assertRefused({**base(), "SYNEDARA_AI": "on"}, BANKS, "SYNEDARA_LLM_PROVIDER")
        validate({**base(), "SYNEDARA_AI": "on", "SYNEDARA_LLM_PROVIDER": "openai"}, BANKS)

    def test_online(self):
        validate({**base(), **ONLINE}, BANKS)
        self.assertRefused({**base(), **ONLINE, "SYNEDARA_AUTH_URL": ""}, BANKS, "SYNEDARA_AUTH_URL")
        self.assertRefused({**base(), **ONLINE, "SYNEDARA_REALM": "master"}, BANKS, "master")
        self.assertRefused({**base(), **ONLINE, "SYNEDARA_MCP_DEFAULT_BANK": "other"}, BANKS, "configured banks")
        self.assertRefused({**base(), **ONLINE, "SYNEDARA_MCP_URL": "https://elsewhere.test"}, BANKS, "must use the host")
        self.assertRefused({**base(), **ONLINE, "SYNEDARA_MCP_URL": "https://mcp.synedara.test/x"}, BANKS, "without a path")
        self.assertRefused({**base(), **ONLINE, "SYNEDARA_AUTH_HOSTNAME": "mcp.synedara.test",
                            "SYNEDARA_AUTH_URL": "https://mcp.synedara.test"}, BANKS, "must differ")
        validate({**base(), **ONLINE, "SYNEDARA_DCR_TRUSTED_HOSTS": "claude.ai, chatgpt.com"}, BANKS)
        for hosts in ("claude.ai,https://chatgpt.com", "bad host", "claude.ai,,", "*.example.test"):
            self.assertRefused({**base(), **ONLINE, "SYNEDARA_DCR_TRUSTED_HOSTS": hosts}, BANKS,
                               "SYNEDARA_DCR_TRUSTED_HOSTS")

    def test_rules_for_the_remaining_settings(self):
        good = {"SYNEDARA_LAN_BIND": "192.0.2.10", "SYNEDARA_CONSOLE_BIND": "::", "SYNEDARA_ENGINE_CPUS": "2.5",
                "SYNEDARA_ENGINE_MEMORY": "6g", "SYNEDARA_GATEWAY_MEMORY": "512MiB",
                "SYNEDARA_PUBLIC_TRUSTED_PROXIES": "10.0.0.0/8 192.168.1.1", "SYNEDARA_RERANKER_PROVIDER": "rrf",
                "SYNEDARA_ENGINE_IMAGE_OVERRIDE": "ghcr.io/vectorize-io/hindsight:1.1.0@sha256:" + "a" * 64,
                "SYNEDARA_MIN_RAM_MB_LOCAL": "4096", "SYNEDARA_CLIENT_DEFAULT_BANK": "test-b",
                "SYNEDARA_EXTRA_LAN_PORTS": "8760,8761",
                "SYNEDARA_ENGINE_THREADS": "12", "SYNEDARA_RERANKER_CANDIDATES_LOW": "0",
                "SYNEDARA_RERANKER_BUCKET_BATCHING": "false", "SYNEDARA_REFLECT_MAX_ITERATIONS": "1",
                "SYNEDARA_REFLECT_WALL_TIMEOUT": "0", "SYNEDARA_CLIENT_AUTO_INJECT": "pages"}
        validate({**base(), **good}, BANKS)
        validate({**base(), "SYNEDARA_ENGINE_IMAGE_OVERRIDE": "registry.local:5000/team/engine:latest"}, BANKS)
        for image in ("Registry.Local:5000/a__b/c---d:1.0", "[::1]:5000/x/engine:v2",
                      "engine@sha256:" + "b" * 64):  # Docker's reference grammar allows these
            validate({**base(), "SYNEDARA_ENGINE_IMAGE_OVERRIDE": image}, BANKS)
        validate({**base(), "SYNEDARA_ENGINE_MEMORY": "6m", "SYNEDARA_ENGINE_CPUS": "0.01"}, BANKS)
        for key, value in (("SYNEDARA_LAN_BIND", "memory.lan"), ("SYNEDARA_ENROLL_BIND", "0.0.0.0:8753"),
                           ("SYNEDARA_ENGINE_CPUS", "0"), ("SYNEDARA_ENGINE_CPUS", "two"),
                           ("SYNEDARA_ENGINE_MEMORY", "4"), ("SYNEDARA_AUTH_MEMORY", "1 gigabyte"),
                           ("SYNEDARA_PUBLIC_TRUSTED_PROXIES", "10.0.0.0/8,192.168.0.0/16"),
                           ("SYNEDARA_PUBLIC_TRUSTED_PROXIES", "everyone"),
                           ("SYNEDARA_RERANKER_PROVIDER", "none"),
                           ("SYNEDARA_ENGINE_IMAGE_OVERRIDE", "hindsight latest"),
                           ("SYNEDARA_ENGINE_IMAGE_OVERRIDE", "ghcr.io/vectorize-io/hindsight"),
                           ("SYNEDARA_MIN_DISK_GB_ONLINE", "lots"), ("SYNEDARA_MIN_RAM_MB_ONLINE", "²"),
                           ("SYNEDARA_CLIENT_DEFAULT_BANK", "test-z"), ("SYNEDARA_EXTRA_LAN_PORTS", "8760,8760"),
                           ("SYNEDARA_EXTRA_LAN_PORTS", "memory.lan:8760"),  # a bind is an IP address
                           ("SYNEDARA_ENGINE_MEMORY", "0g"), ("SYNEDARA_ENGINE_MEMORY", "1b"),  # below Docker's 6m
                           ("SYNEDARA_ENGINE_CPUS", "0.001"),  # below Docker's 0.01
                           ("SYNEDARA_ENGINE_THREADS", "0"), ("SYNEDARA_ENGINE_THREADS", "eight"),
                           ("SYNEDARA_ENGINE_THREADS", "257"),
                           ("SYNEDARA_RERANKER_CANDIDATES_LOW", "-1"), ("SYNEDARA_RERANKER_CANDIDATES_LOW", "lots"),
                           ("SYNEDARA_RERANKER_BUCKET_BATCHING", "yes"), ("SYNEDARA_REFLECT_MAX_ITERATIONS", "0"),
                           ("SYNEDARA_REFLECT_WALL_TIMEOUT", "5m"), ("SYNEDARA_CLIENT_AUTO_INJECT", "always"),
                           ("SYNEDARA_PUBLIC_TRUSTED_PROXIES", "10.0.0.0/255.0.0.0"),
                           ("SYNEDARA_PUBLIC_TRUSTED_PROXIES", "fe80::1%eth0")):
            with self.subTest(key=key, value=value):
                self.assertRefused({**base(), key: value}, BANKS, key)

    def test_https_needs_files_that_load(self):
        with self.assertRaisesRegex(SynedaraError, "cannot be loaded"):
            validate({**base(), "SYNEDARA_CONSOLE_TLS": "on", "SYNEDARA_CONSOLE_TLS_CERT": "/nonexistent/cert.pem",
                      "SYNEDARA_CONSOLE_TLS_KEY": "/nonexistent/key.pem"}, BANKS)

    def test_pass_through_prefixes(self):
        validate_pass_through({"HINDSIGHT_API_LLM_MODEL": "m"}, ("HINDSIGHT_API_LLM_",), "x")
        with self.assertRaises(SynedaraError):
            validate_pass_through({"PATH": "/tmp"}, ("HINDSIGHT_API_",), "x")

    def test_a_key_the_stack_sets_is_refused_not_silently_overridden(self):
        validate_pass_through({"HINDSIGHT_API_RETAIN_CHUNK_SIZE": "4000"}, ("HINDSIGHT_API_",), "x")
        for key, text in (("HINDSIGHT_API_RERANKER_MAX_CANDIDATES_LOW", "SYNEDARA_RERANKER_CANDIDATES_LOW"),
                          ("HINDSIGHT_API_REFLECT_MAX_ITERATIONS", "SYNEDARA_REFLECT_MAX_ITERATIONS"),
                          ("HINDSIGHT_API_ENABLE_KB", "fixed by Synedara")):
            with self.subTest(key=key), self.assertRaisesRegex(SynedaraError, text):
                validate_pass_through({key: "1"}, ("HINDSIGHT_API_",), "x")


class LocalApiUrlTest(unittest.TestCase):
    def test_wildcard_and_specific_binds(self):
        self.assertEqual(local_api_url({"SYNEDARA_LAN_BIND": "0.0.0.0", "SYNEDARA_LAN_PORT": "8750"}), "http://127.0.0.1:8750")
        self.assertEqual(local_api_url({"SYNEDARA_LAN_BIND": "192.0.2.10", "SYNEDARA_LAN_PORT": "8750"}), "http://192.0.2.10:8750")
        self.assertEqual(local_api_url({"SYNEDARA_LAN_BIND": "::", "SYNEDARA_LAN_PORT": "8750"}), "http://[::1]:8750")
        self.assertEqual(local_api_url({"SYNEDARA_LAN_BIND": "fd00::5", "SYNEDARA_LAN_PORT": "1"}), "http://[fd00::5]:1")


class SecretsTest(unittest.TestCase):
    def test_generate_keep_import(self):
        generated = complete_secrets({}, {}, "local")
        self.assertEqual(set(generated), {"SYNEDARA_TENANT_API_KEY", "SYNEDARA_MCP_TOKEN", "SYNEDARA_ADMIN_UI_KEY"})
        self.assertTrue(all(len(v) >= 40 for v in generated.values()))
        kept = complete_secrets(generated, {}, "local")
        self.assertEqual(kept, generated)
        imported = complete_secrets(generated, {"SYNEDARA_TENANT_API_KEY": "existing-key"}, "online")
        self.assertEqual(imported["SYNEDARA_TENANT_API_KEY"], "existing-key")
        self.assertIn("SYNEDARA_KC_ADMIN_PASSWORD", imported)

    def test_unknown_import_refused(self):
        with self.assertRaises(SynedaraError):
            complete_secrets({}, {"SOMETHING": "x"}, "local")


class EnvFileTest(unittest.TestCase):
    def test_written_private_and_read_back(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "x.env")
            write_env(path, {"A": "1", "B": "two words"}, header="h")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(read_env(path), {"A": "1", "B": "two words"})

    def test_bad_line_reported_with_position(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "x.env")
            path.write_text("A=1\nnot a line\n")
            with self.assertRaises(SynedaraError) as e:
                read_env(path)
            self.assertIn("x.env:2", str(e.exception))

    def test_multiline_value_refused(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SynedaraError):
                write_env(Path(d, "x.env"), {"A": "1\n2"})


if __name__ == "__main__":
    unittest.main()


class RerankerTest(unittest.TestCase):
    def test_every_reranker_of_the_pinned_engine(self):
        """engine/cross_encoder.py create_cross_encoder at v1.3.0: the providers it builds."""
        from synedara_cli import settings as core
        upstream = (core.REPO / "hindsight/hindsight-api-slim/hindsight_api/engine/cross_encoder.py").read_text()
        import re as _re
        built = set(_re.findall(r'elif provider == "([a-z0-9-]+)"|if provider == "([a-z0-9-]+)"', upstream))
        built = {a or b for a, b in built}
        self.assertEqual(sorted(built - set(core.RERANKERS)), [])
        self.assertEqual(sorted(set(core.RERANKERS) - built), [])


class TypedSecretTest(unittest.TestCase):
    """SYN-48: one rule for a secret a person types (wizard, Console, terminal) or imports (--secrets-file)."""

    def test_the_rules(self):
        from synedara_cli import settings as core
        self.assertIsNone(core.typed_secret_problem("a-long-enough-key", minimum=12, spaces=False))
        self.assertIn("at least 12", core.typed_secret_problem("short", minimum=12, spaces=False))
        self.assertIn("no spaces", core.typed_secret_problem("has a space inside", minimum=12, spaces=False))
        self.assertIsNone(core.typed_secret_problem("a pass phrase is fine", minimum=12))
        self.assertIn("start or end", core.typed_secret_problem(" padded-password ", minimum=12))
        self.assertIn("single line", core.typed_secret_problem("two\nlines-here", minimum=1))
        self.assertIn("empty", core.typed_secret_problem("", minimum=1))

    def test_an_imported_client_key_is_checked(self):
        from synedara_cli import settings as core
        with self.assertRaises(core.SynedaraError) as e:
            core.complete_secrets({}, {"SYNEDARA_TENANT_API_KEY": "has space"}, "local")
        self.assertIn("SYNEDARA_TENANT_API_KEY", str(e.exception))
        self.assertNotIn("has space", str(e.exception))
        done = core.complete_secrets({}, {"SYNEDARA_TENANT_API_KEY": "kept-from-the-old-install"}, "local")
        self.assertEqual(done["SYNEDARA_TENANT_API_KEY"], "kept-from-the-old-install")
