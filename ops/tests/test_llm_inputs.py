"""LLM logins and engine settings from files (guide 6.2): Codex login import, the settings that point at it,
its mount, file-mode checks, and no credential on the command line."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli import llm
from synedara_cli.settings import Install
from synedara_cli.util import SynedaraError, read_env

from .support import FakeRunner, secrets_in
from .test_cli_lifecycle import InstallHarness, run_cli

AUTH = {"tokens": {"access_token": "test-codex-access-token", "refresh_token": "test-codex-refresh-token",
                   "account_id": "test-account"}, "last_refresh": "2026-10-01T00:00:00Z"}


def codex_dir(parent, name="codex-login", auth=AUTH):
    path = Path(parent) / name
    path.mkdir()
    (path / "auth.json").write_text(json.dumps(auth))
    (path / "history.jsonl").write_text("private session history\n")
    return path


class ParseTest(unittest.TestCase):
    def test_specs(self):
        self.assertEqual(llm.parse_login("/x/codex"), ("", Path("/x/codex")))
        self.assertEqual(llm.parse_login("2=/x/codex"), ("2", Path("/x/codex")))
        self.assertEqual(llm.parse_login("RETAIN_1=/x/c"), ("RETAIN_1", Path("/x/c")))
        self.assertEqual(llm.parse_login("/x/a=b"), ("", Path("/x/a=b")))   # "=" inside a path
        self.assertEqual(llm.parse_login("primary=/x"), ("", Path("primary=/x")))  # not a member key

    def test_settings_and_paths(self):
        self.assertEqual(llm.env_key(""), "HINDSIGHT_API_LLM_CODEX_HOME")
        self.assertEqual(llm.env_key("2"), "HINDSIGHT_API_LLM_2_CODEX_HOME")
        self.assertEqual(llm.env_key("MENTAL_MODEL_REFRESH_1"), "HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_1_CODEX_HOME")
        self.assertEqual(llm.container_path(""), "/home/hindsight/.synedara-codex")
        self.assertEqual(llm.container_path("RETAIN_1"), "/home/hindsight/.synedara-codex-retain-1")
        self.assertEqual(llm.login_name("2"), "codex-2")

    def test_upstream_names(self):
        config = (Path(__file__).resolve().parents[2] /
                  "hindsight/hindsight-api-slim/hindsight_api/config.py").read_text()
        self.assertIn('ENV_LLM_CODEX_HOME = "HINDSIGHT_API_LLM_CODEX_HOME"', config)
        self.assertIn('base = f"HINDSIGHT_API_{prefix}LLM_{index}_"', config)
        self.assertIn('codex_home=os.getenv(base + "CODEX_HOME")', config)
        for op in llm.OPERATIONS:
            self.assertIn(f'"{op}_"', config)


class CredentialNameTest(unittest.TestCase):
    """Which pass-through names count as credentials (refused on the command line, guide 6.2)."""

    def test_names(self):
        from synedara_cli.settings import SECRET_NAME
        credentials = ("HINDSIGHT_API_LLM_API_KEY", "HINDSIGHT_API_LLM_2_API_KEY", "HINDSIGHT_API_MCP_AUTH_TOKEN",
                       "HINDSIGHT_API_FILE_PARSER_IRIS_TOKEN", "HINDSIGHT_API_FILE_STORAGE_S3_SECRET_ACCESS_KEY",
                       "HINDSIGHT_API_FILE_STORAGE_AZURE_ACCOUNT_KEY", "HINDSIGHT_API_WEBHOOK_SECRET",
                       "HINDSIGHT_API_OTEL_EXPORTER_OTLP_HEADERS", "HINDSIGHT_API_LLM_DEFAULT_HEADERS",
                       "HINDSIGHT_API_LLM_VERTEXAI_SERVICE_ACCOUNT_KEY", "HINDSIGHT_API_DB_PASSWORD",
                       "HINDSIGHT_API_GOOGLE_CREDENTIALS", "HINDSIGHT_API_FILE_STORAGE_S3_ACCESS_KEY_ID",
                       "HINDSIGHT_API_DATABASE_URL", "HINDSIGHT_API_READ_DATABASE_URL",
                       "HINDSIGHT_API_LLM_LITELLMROUTER_CONFIG", "HINDSIGHT_API_RETAIN_LLM_2_LITELLMROUTER_CONFIG")
        settings = ("HINDSIGHT_API_RECALL_MAX_TOKENS", "HINDSIGHT_API_RETAIN_MAX_COMPLETION_TOKENS",
                    "HINDSIGHT_API_TOKENIZER_ENCODING", "HINDSIGHT_API_EMBEDDINGS_ONNX_TOKENIZER_NAME_OR_PATH",
                    "HINDSIGHT_API_RERANKER_LITELLM_MAX_TOKENS_PER_DOC", "HINDSIGHT_API_RETAIN_BATCH_TOKENS",
                    "HINDSIGHT_API_XAI_OAUTH_TOKEN_PATH", "HINDSIGHT_API_LLM_MODEL", "HINDSIGHT_API_LLM_PROVIDER",
                    "HINDSIGHT_API_RERANKER_SEND_BANK_AS_HEADER", "HINDSIGHT_API_XAI_OAUTH_DEBUG_HEADERS")
        self.assertEqual([n for n in credentials if not SECRET_NAME.search(n)], [])
        self.assertEqual([n for n in settings if SECRET_NAME.search(n)], [])


class ReadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_refusals(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(SynedaraError, "cannot read auth.json"):
            llm.read_logins([str(empty)])
        with self.assertRaisesRegex(SynedaraError, "holds no tokens"):
            llm.read_logins([str(codex_dir(self.tmp, "nologin", {"OPENAI_API_KEY": None}))])
        good = codex_dir(self.tmp)
        with self.assertRaisesRegex(SynedaraError, "given twice"):
            llm.read_logins([str(good), str(good)])

    def test_placing_as_the_engine_user(self):
        install = Install(self.tmp / "rt")
        runner = FakeRunner()
        logins = llm.read_logins([str(codex_dir(self.tmp)), f"1={codex_dir(self.tmp, 'second')}"])
        with mock.patch.object(llm.os, "geteuid", return_value=llm.ENGINE_UID):
            homes = llm.place_logins(install, runner, "engine-image", logins)
            again = llm.place_logins(install, runner, "engine-image", logins[:1])  # replaces in place
        self.assertEqual(homes, {"HINDSIGHT_API_LLM_CODEX_HOME": "/home/hindsight/.synedara-codex",
                                 "HINDSIGHT_API_LLM_1_CODEX_HOME": "/home/hindsight/.synedara-codex-1"})
        self.assertEqual(again, {"HINDSIGHT_API_LLM_CODEX_HOME": "/home/hindsight/.synedara-codex"})
        for name in ("codex", "codex-1"):
            path = install.runtime / "llm" / name
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(path / "auth.json").st_mode), 0o600)
            self.assertEqual(json.loads((path / "auth.json").read_text()), AUTH)
            self.assertEqual(sorted(p.name for p in path.iterdir()), ["auth.json"])  # no history copied
        self.assertEqual(sorted(p.name for p in (install.runtime / "llm").iterdir()), ["codex", "codex-1"])
        self.assertEqual(install.state()["codex_logins"], ["", "1"])
        self.assertEqual(runner.calls, [])

    def test_placing_as_another_user_uses_a_root_container(self):
        install = Install(self.tmp / "rt")
        runner = FakeRunner()
        logins = llm.read_logins([str(codex_dir(self.tmp))])
        with mock.patch.object(llm.os, "geteuid", return_value=4242):
            llm.place_logins(install, runner, "engine-image@sha256:x", logins)
        chown = runner.commands("docker", "run")
        self.assertEqual(len(chown), 1)
        self.assertEqual(chown[0][:8], ["docker", "run", "--rm", "--network", "none", "--user", "0:0", "--entrypoint"])
        self.assertIn("engine-image@sha256:x", chown[0])
        self.assertEqual(chown[0][-3:], ["-R", "1000:1000", "/target"])
        self.assertIn(f"{install.runtime / 'llm' / '.codex.new'}:/target", chown[0])
        self.assertEqual(secrets_in(" ".join(chown[0]), {"t": "test-codex-refresh-token"}), [])

    def test_placing_as_root_changes_owner(self):
        install = Install(self.tmp / "rt")
        logins = llm.read_logins([str(codex_dir(self.tmp))])
        with mock.patch.object(llm.os, "geteuid", return_value=0), mock.patch.object(llm.os, "chown") as chown:
            llm.place_logins(install, FakeRunner(), "img", logins)
        owned = {Path(c.args[0]).name for c in chown.call_args_list}
        self.assertEqual(owned, {".codex.new", "auth.json"})
        self.assertTrue(all(c.args[1:] == (1000, 1000) for c in chown.call_args_list))


class CliTest(InstallHarness):
    """install and configure with the new inputs (fake Docker, stub engine)."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(llm.os, "geteuid", return_value=llm.ENGINE_UID)
        patcher.start()
        self.addCleanup(patcher.stop)
        # ai=on installs verify the LLMs inside the engine (test_guard_providers covers that step)
        patcher = mock.patch("synedara_cli.operations.provider_results", return_value=[("OK", "LLM verified")])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.login = codex_dir(self.tmp.name)

    def private(self, name, text, mode=0o600):
        path = Path(self.tmp.name, name)
        path.write_text(text)
        os.chmod(path, mode)
        return path

    def test_codex_login_at_ai_on(self):
        code, out, err = self.install("--set", "SYNEDARA_AI=on", "--set", "SYNEDARA_LLM_PROVIDER=openai-codex",
                                      "--codex-login", str(self.login),
                                      "--llm-setting", "HINDSIGHT_API_LLM_MODEL=test-model")
        self.assertEqual(code, 0, err)
        llm_env = read_env(self.runtime / "engine-llm.env")
        self.assertEqual(llm_env["HINDSIGHT_API_LLM_CODEX_HOME"], "/home/hindsight/.synedara-codex")
        rendered = (self.runtime / "rendered" / "compose.codex.yaml").read_text()
        self.assertIn(f'"{self.runtime}/llm/codex:/home/hindsight/.synedara-codex"', rendered)
        up = next(c for c in self.runner.commands("docker", "compose") if "up" in c and "--remove-orphans" in c)
        self.assertIn(str(self.runtime / "rendered" / "compose.codex.yaml"), up)
        self.assertEqual(secrets_in(out + err, {"a": "test-codex-access-token", "r": "test-codex-refresh-token"}), [])
        # a failover member's login later, through configure
        member = codex_dir(self.tmp.name, "member")
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--codex-login", f"1={member}"],
                                 self.runner)
        self.assertEqual(code, 0, err)
        llm_env = read_env(self.runtime / "engine-llm.env")
        self.assertEqual(llm_env["HINDSIGHT_API_LLM_1_CODEX_HOME"], "/home/hindsight/.synedara-codex-1")
        self.assertEqual(llm_env["HINDSIGHT_API_LLM_CODEX_HOME"], "/home/hindsight/.synedara-codex")
        rendered = (self.runtime / "rendered" / "compose.codex.yaml").read_text()
        self.assertIn(f'"{self.runtime}/llm/codex-1:/home/hindsight/.synedara-codex-1"', rendered)

    def test_codex_provider_needs_a_login(self):
        code, out, err = self.install("--set", "SYNEDARA_AI=on", "--set", "SYNEDARA_LLM_PROVIDER=openai-codex",
                                      "--llm-setting", "HINDSIGHT_API_LLM_MODEL=test-model")
        self.assertEqual(code, 1)
        self.assertIn("needs a Codex login", err)

    def test_bad_login_refused_before_anything_is_written(self):
        code, out, err = self.install("--codex-login", str(Path(self.tmp.name, "nowhere")))
        self.assertEqual(code, 1)
        self.assertIn("cannot read auth.json", err)
        self.assertFalse((self.runtime / "settings.env").exists())

    def test_engine_env_file(self):
        values = "HINDSIGHT_API_OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer test-otel-secret\n" \
                 "HINDSIGHT_API_OTEL_TRACES_ENABLED=true\n"
        loose = self.private("engine-loose.env", values, 0o644)
        code, out, err = self.install("--engine-env", str(loose))
        self.assertEqual(code, 1)
        self.assertIn("must be 0600 or stricter", err)
        self.assertFalse((self.runtime / "settings.env").exists())
        strict = self.private("engine.env", values, 0o400)
        code, out, err = self.install("--engine-env", str(strict))
        self.assertEqual(code, 0, err)
        written = read_env(self.runtime / "engine.env")
        self.assertEqual(written["HINDSIGHT_API_OTEL_EXPORTER_OTLP_HEADERS"], "Authorization=Bearer test-otel-secret")
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime / "engine.env").st_mode), 0o600)
        self.assertNotIn("test-otel-secret", out + err)

    def test_no_credential_on_the_command_line(self):
        for option, key in (("--engine-setting", "HINDSIGHT_API_OTEL_EXPORTER_OTLP_HEADERS"),
                            ("--llm-setting", "HINDSIGHT_API_LLM_API_KEY"),
                            ("--llm-setting", "HINDSIGHT_API_LLM_2_API_KEY"),
                            ("--engine-setting", "HINDSIGHT_API_TENANT_API_KEY")):
            code, out, err = self.install(option, f"{key}=test-value")
            self.assertEqual(code, 1, key)
            self.assertIn("a credential never goes on the command line", err)
            self.assertFalse((self.runtime / "settings.env").exists())

    def test_settings_that_hold_no_credential_are_accepted_on_the_command_line(self):
        """Token limits and tokenizer names are not credentials (upstream config.py names them *_TOKENS,
        TOKENIZER_*, *_TOKEN_PATH)."""
        code, out, err = self.install("--engine-setting", "HINDSIGHT_API_RECALL_MAX_TOKENS=4096",
                                      "--engine-setting", "HINDSIGHT_API_RETAIN_MAX_COMPLETION_TOKENS=2048",
                                      "--engine-setting", "HINDSIGHT_API_TOKENIZER_ENCODING=cl100k_base",
                                      "--engine-setting", "HINDSIGHT_API_REFLECT_MAX_CONTEXT_TOKENS=8000")
        self.assertEqual(code, 0, err)
        written = read_env(self.runtime / "engine.env")
        self.assertEqual(written["HINDSIGHT_API_RECALL_MAX_TOKENS"], "4096")
        self.assertEqual(written["HINDSIGHT_API_TOKENIZER_ENCODING"], "cl100k_base")

    def test_codex_login_clash_is_refused_before_anything_is_written(self):
        code, out, err = self.install("--set", "SYNEDARA_AI=on", "--set", "SYNEDARA_LLM_PROVIDER=openai-codex",
                                      "--codex-login", str(self.login),
                                      "--llm-setting", "HINDSIGHT_API_LLM_CODEX_HOME=/elsewhere")
        self.assertEqual(code, 1)
        self.assertIn("set by --codex-login, also given otherwise: HINDSIGHT_API_LLM_CODEX_HOME", err)
        self.assertFalse((self.runtime / "settings.env").exists())
        self.assertFalse((self.runtime / "llm").exists())

    def test_codex_login_clash_through_configure_writes_nothing(self):
        self.assertEqual(self.install()[0], 0)
        files = ("settings.env", "banks.json", "secrets.env", "engine-llm.env")
        before = {n: (self.runtime / n).read_text() if (self.runtime / n).exists() else None for n in files}
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set", "SYNEDARA_AI=on",
                                  "--set", "SYNEDARA_LLM_PROVIDER=openai-codex", "--codex-login", str(self.login),
                                  "--llm-setting", "HINDSIGHT_API_LLM_CODEX_HOME=/elsewhere"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("set by --codex-login, also given otherwise", err)
        self.assertEqual({n: (self.runtime / n).read_text() if (self.runtime / n).exists() else None for n in files},
                         before)
        self.assertFalse((self.runtime / "llm").exists())

    def test_codex_home_given_with_the_same_value_is_accepted(self):
        code, out, err = self.install("--set", "SYNEDARA_AI=on", "--set", "SYNEDARA_LLM_PROVIDER=openai-codex",
                                      "--codex-login", str(self.login),
                                      "--llm-setting", "HINDSIGHT_API_LLM_CODEX_HOME=/home/hindsight/.synedara-codex",
                                      "--llm-setting", "HINDSIGHT_API_LLM_MODEL=test-model")
        self.assertEqual(code, 0, err)

    def test_ai_on_without_llm_settings_names_the_file_option(self):
        code, out, err = self.install("--set", "SYNEDARA_AI=on", "--set", "SYNEDARA_LLM_PROVIDER=openai")
        self.assertEqual(code, 1)
        self.assertIn("--llm-env FILE", err)

    def test_claude_token_goes_through_llm_env(self):
        # CLAUDE_CODE_OAUTH_TOKEN is not an engine name: refused, with the mapping in docs/install.md
        bad = self.private("claude.env", "CLAUDE_CODE_OAUTH_TOKEN=test-claude-token\n")
        code, out, err = self.install("--set", "SYNEDARA_AI=on", "--set", "SYNEDARA_LLM_PROVIDER=claude-code",
                                      "--llm-env", str(bad))
        self.assertEqual(code, 1)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN is not an engine setting", err)
        good = self.private("claude-ok.env", "HINDSIGHT_API_LLM_API_KEY=test-claude-token\n"
                                             "HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_1_PROVIDER=claude-code\n"
                                             "HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_1_API_KEY=test-claude-token\n")
        code, out, err = self.install("--set", "SYNEDARA_AI=on", "--set", "SYNEDARA_LLM_PROVIDER=claude-code",
                                      "--llm-env", str(good))
        self.assertEqual(code, 0, err)
        self.assertEqual(read_env(self.runtime / "engine-llm.env")["HINDSIGHT_API_LLM_API_KEY"], "test-claude-token")
        self.assertNotIn("test-claude-token", out + err)


if __name__ == "__main__":
    unittest.main()
