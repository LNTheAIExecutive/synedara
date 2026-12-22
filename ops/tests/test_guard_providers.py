"""Guard and check (guide 6.4): every LLM verified on its own, staggered nightly reset, per-bank page policy."""
import importlib
import json
import tempfile
import threading
import unittest
from unittest import mock
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from synedara_cli import llm_probe, operations
from synedara_cli.settings import Install, validate
from synedara_cli.util import SynedaraError, write_env

from .support import FakeRunner, result, starts
from .test_cli_operations import Base


def probe_output(*rows):
    return result(stdout="".join(f"{llm_probe.PREFIX}{json.dumps(r)}\n" for r in rows))


def row(position, provider, model, status, error="", slot="default"):
    return {"slot": slot, "position": position, "role": "primary" if position == 0 else f"member {position}",
            "provider": provider, "model": model, "status": status, "error": error}


class StaggerTest(unittest.TestCase):
    def test_offset_is_crc32_of_bank_and_page_modulo_the_window(self):
        offset = zlib.crc32(b"bank-x/page-y") % 120
        start = 3 * 60 + offset
        self.assertEqual(operations.staggered_cron("0 3 * * *", 120, "bank-x", "page-y"),
                         f"{start % 60} {start // 60} * * *")

    def test_deterministic_spread_and_inside_the_window(self):
        crons = {operations.staggered_cron("0 3 * * *", "120", "b", f"page-{i}") for i in range(200)}
        self.assertGreater(len(crons), 60)  # spread, not one minute
        for cron in crons:
            minute, hour, *rest = cron.split()
            self.assertEqual(rest, ["*", "*", "*"])
            self.assertTrue(180 <= int(hour) * 60 + int(minute) < 300, cron)
        self.assertEqual(operations.staggered_cron("0 3 * * *", 120, "b", "page-7"),
                         operations.staggered_cron("0 3 * * *", 120, "b", "page-7"))

    def test_wraps_past_midnight(self):
        for i in range(50):
            minute, hour, *_ = operations.staggered_cron("50 23 * * *", 120, "b", f"p{i}").split()
            total = int(hour) * 60 + int(minute)
            self.assertTrue(total >= 23 * 60 + 50 or total < 110, (hour, minute))

    def test_full_refresh_cron_counts(self):
        self.assertTrue(operations.refreshes_too_often({"full_refresh_cron": "0 * * * *"}))
        self.assertFalse(operations.refreshes_too_often({"full_refresh_cron": "0 3 * * 0"}))

    def test_settings(self):
        base = {**Install("/nonexistent").pins(), **Install("/nonexistent").defaults()}
        banks = [{"id": "test-a"}]
        self.assertEqual(base["SYNEDARA_GUARD_RESET_WINDOW_MINUTES"], "120")
        validate(base, banks)
        validate({**base, "SYNEDARA_GUARD_NIGHTLY_CRON": "30 23 * * *"}, banks)  # every day: may wrap
        for key, value, text in (("SYNEDARA_GUARD_RESET_WINDOW_MINUTES", "0", "1 to 1440"),
                                 ("SYNEDARA_GUARD_RESET_WINDOW_MINUTES", "1441", "1 to 1440"),
                                 ("SYNEDARA_GUARD_NIGHTLY_CRON", "0 */2 * * *", "fixed minute and hour"),
                                 ("SYNEDARA_GUARD_NIGHTLY_CRON", "30 23 * * 1", "cross midnight")):
            with self.subTest(value=value):
                with self.assertRaisesRegex(SynedaraError, text):
                    validate({**base, key: value}, banks)


class GuardPolicyTest(Base):
    def test_nightly_bank_gets_staggered_times_and_manual_bank_no_schedule(self):
        banks = [{"id": "test-a"}, {"id": "test-b", "page_trigger": "manual"}]
        (self.runtime / "banks.json").write_text(json.dumps(banks))
        self.engine.pages["test-a"] = [
            {"id": "p1", "name": "busy", "trigger": {"refresh_after_consolidation": True}},
            {"id": "p2", "name": "hourly full", "trigger": {"refresh_cron": "0 2 * * *", "full_refresh_cron": "0 * * * *"}},
        ]
        self.engine.pages["test-b"] = [
            {"id": "q1", "name": "scheduled", "trigger": {"refresh_cron": "0 2 * * *", "mode": "delta"}},
            {"id": "q2", "name": "already manual", "trigger": {"refresh_after_consolidation": False, "refresh_cron": None}},
        ]
        code, out, err = self.cli("guard", runner=FakeRunner())
        self.assertEqual(code, 1, err)  # the two runaway pages are findings
        a = {p["id"]: p["trigger"] for p in self.engine.pages["test-a"]}
        self.assertEqual(a["p1"]["refresh_cron"], operations.staggered_cron("0 3 * * *", 120, "test-a", "p1"))
        self.assertIs(a["p1"]["refresh_after_consolidation"], False)
        self.assertEqual(a["p2"]["refresh_cron"], operations.staggered_cron("0 3 * * *", 120, "test-a", "p2"))
        self.assertIsNone(a["p2"]["full_refresh_cron"])
        b = {p["id"]: p["trigger"] for p in self.engine.pages["test-b"]}
        self.assertEqual(b["q1"], {"refresh_cron": None, "mode": "delta", "refresh_after_consolidation": False,
                                   "full_refresh_cron": None})
        self.assertEqual(out.count("FINDING"), 2)
        self.assertEqual(out.count("POLICY"), 1)
        patched = [r for r in self.engine.requests if r[0] == "PATCH"]
        self.assertEqual(len(patched), 3)  # q2 already had no schedule

    def test_manual_policy_alone_is_not_a_finding(self):
        (self.runtime / "banks.json").write_text(json.dumps([{"id": "test-a", "page_trigger": "manual"}]))
        self.engine.pages["test-a"] = [{"id": "p1", "name": "x", "trigger": {"refresh_cron": "0 2 * * *"}}]
        code, out, err = self.cli("guard", runner=FakeRunner())
        self.assertEqual(code, 0, out + err)
        self.assertIn("OK no findings", out)


class ProviderTest(Base):
    def setUp(self):
        super().setUp()
        settings = Install(self.runtime).own_settings()
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_AI": "on", "SYNEDARA_LLM_PROVIDER": "openai-codex"})
        write_env(self.runtime / "engine-llm.env", {"HINDSIGHT_API_LLM_MODEL": "gpt-test",
                                                    "HINDSIGHT_API_LLM_1_PROVIDER": "anthropic",
                                                    "HINDSIGHT_API_LLM_1_MODEL": "claude-test"})

    def runner(self, output):
        return FakeRunner([(starts("docker", "exec", "-i", "synedara-engine", "python3"), output)])

    def guard(self, output):
        runner = self.runner(output)
        code, out, err = self.cli("guard", runner=runner)
        return code, out, err, runner

    def test_probe_runs_in_the_engine(self):
        code, out, err, runner = self.guard(probe_output(row(0, "openai-codex", "gpt-test", "ok"),
                                                         row(1, "anthropic", "claude-test", "ok")))
        self.assertEqual(code, 0, out + err)
        call = next(c for c in runner.calls if c.args[:3] == ["docker", "exec", "-i"])
        self.assertEqual(call.args, ["docker", "exec", "-i", "synedara-engine", "python3", "-I", "-"])
        self.assertEqual(call.kwargs["input_text"], Path(llm_probe.__file__).read_text())
        self.assertIn("OK LLM primary openai-codex/gpt-test: verified", out)
        self.assertIn("OK LLM member 1 anthropic/claude-test: verified", out)
        self.assertEqual([r for r in self.engine.requests if r[1].endswith("/reflect")], [])  # no reflect

    def test_failing_primary_fails_even_when_the_member_passes(self):
        code, out, err, _ = self.guard(probe_output(
            row(0, "openai-codex", "gpt-test", "failed", "RuntimeError: model gpt-test is not supported"),
            row(1, "anthropic", "claude-test", "ok")))
        self.assertEqual(code, 1)
        self.assertIn("FINDING LLM primary openai-codex/gpt-test: RuntimeError: model gpt-test is not supported", out)

    def test_failing_member_fails(self):
        code, out, err, _ = self.guard(probe_output(row(0, "openai-codex", "gpt-test", "ok"),
                                                    row(1, "anthropic", "claude-test", "failed", "401 auth")))
        self.assertEqual(code, 1)
        self.assertIn("FINDING LLM member 1 anthropic/claude-test: 401 auth", out)

    def test_quota_is_a_warning(self):
        code, out, err, _ = self.guard(probe_output(row(0, "openai-codex", "gpt-test", "quota", "429 usage_limit_reached"),
                                                    row(1, "anthropic", "claude-test", "ok")))
        self.assertEqual(code, 0, out)
        self.assertIn("WARNING LLM primary openai-codex/gpt-test: quota exhausted", out)

    def test_per_operation_chain_is_named(self):
        code, out, err, _ = self.guard(probe_output(row(0, "openai-codex", "gpt-test", "ok"),
                                                    row(0, "openai", "gpt-retain", "failed", "x", slot="retain")))
        self.assertEqual(code, 1)
        self.assertIn("LLM retain primary openai/gpt-retain: x", out)

    def test_no_probe_result_fails(self):
        code, out, err, _ = self.guard(result(1, stderr="Traceback ...\nModuleNotFoundError: hindsight_api"))
        self.assertEqual(code, 1)
        self.assertIn("gave no result (exit 1)", out)

    def test_unreadable_probe_output_fails_visibly(self):
        code, out, err, _ = self.guard(result(stdout="SYNEDARA-PROBE {not json\n"))
        self.assertEqual(code, 1)
        self.assertIn("unreadable result", out)

    def test_probe_rows_of_another_shape_fail_visibly(self):
        code, out, err, _ = self.guard(result(stdout="SYNEDARA-PROBE []\n"))
        self.assertEqual(code, 1)
        self.assertIn("unexpected rows", out)

    def test_check_shows_quota_as_a_warning(self):
        findings = operations.Findings()
        operations.record_provider_results(findings, [("WARNING", "LLM primary x/y: quota exhausted"),
                                                      ("OK", "LLM member 1 a/b: verified")])
        self.assertFalse(findings.failed)
        self.assertIn(("WARNING", "LLM primary x/y: quota exhausted"), findings.items)

    def test_check_reports_the_same(self):
        runner = self.runner(probe_output(row(0, "openai-codex", "gpt-test", "ok"),
                                          row(1, "anthropic", "claude-test", "failed", "unreachable")))
        findings = operations.Findings()
        for level, message in operations.provider_results(Install(self.runtime), runner, Install(self.runtime).settings()):
            {"FAIL": findings.fail, "WARNING": findings.note, "OK": findings.ok}[level](message)
        self.assertTrue(findings.failed)
        self.assertIn(("FAIL", "LLM member 1 anthropic/claude-test: unreachable"), findings.items)


class OpenAIModelListTest(unittest.TestCase):
    """The existing openai model-list check stays, now for openai failover members too."""

    def setUp(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                data = json.dumps({"data": [{"id": "gpt-a"}, {"id": "gpt-b"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.install = Install(self.tmp)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def llm(self, member_model):
        write_env(self.install.llm_env_file, {
            "HINDSIGHT_API_LLM_MODEL": "gpt-a", "HINDSIGHT_API_LLM_API_KEY": "k", "HINDSIGHT_API_LLM_BASE_URL": self.base,
            "HINDSIGHT_API_LLM_1_PROVIDER": "openai", "HINDSIGHT_API_LLM_1_MODEL": member_model,
            "HINDSIGHT_API_LLM_1_API_KEY": "k", "HINDSIGHT_API_LLM_1_BASE_URL": self.base})

    def test_members_checked(self):
        self.llm("gpt-b")
        self.assertEqual(len(operations.check_provider(self.install, {"SYNEDARA_LLM_PROVIDER": "openai"})), 2)
        self.llm("gpt-withdrawn")
        with self.assertRaisesRegex(SynedaraError, "LLM member 1 openai/gpt-withdrawn: no longer offered"):
            operations.check_provider(self.install, {"SYNEDARA_LLM_PROVIDER": "openai"})


class ProbeTest(unittest.TestCase):
    def test_classification_and_redaction(self):
        self.assertEqual(llm_probe.classify("Error code: 429 - usage_limit_reached"), "quota")
        self.assertEqual(llm_probe.classify("RateLimitError: rate limit exceeded"), "quota")
        self.assertEqual(llm_probe.classify("401 invalid api key"), "failed")
        self.assertEqual(llm_probe.redact("bad key sk-secret-123456 given", ["sk-secret-123456"]), "bad key <redacted> given")

    def test_credentials_in_the_environment_are_redacted(self):
        secrets = llm_probe.env_secrets({"HINDSIGHT_API_LLM_API_KEY": "sk-env-secret-1", "HINDSIGHT_API_LLM_MODEL": "m1",
                                         "HINDSIGHT_API_LLM_2_DEFAULT_HEADERS": "Authorization=Bearer hdr-secret",
                                         "HINDSIGHT_API_DATABASE_URL": "postgresql://u:dbpass@h/db", "PATH": "/bin",
                                         "HINDSIGHT_CP_ACCESS_KEY": "admin-ui-key-1"})
        self.assertEqual(sorted(secrets), sorted(["sk-env-secret-1", "Authorization=Bearer hdr-secret",
                                                  "postgresql://u:dbpass@h/db", "admin-ui-key-1"]))

    def run_probe_main(self, engine_class):
        """main() against stand-ins for upstream's modules; returns its stdout."""
        import asyncio
        import contextlib
        import io
        import sys
        import types
        memory = types.ModuleType("hindsight_api.engine.memory_engine")
        memory.MemoryEngine = engine_class
        multi = types.ModuleType("hindsight_api.engine.multi_llm")
        multi.MultiLLMProvider = type("MultiLLMProvider", (), {})
        modules = {"hindsight_api": types.ModuleType("hindsight_api"),
                   "hindsight_api.engine": types.ModuleType("hindsight_api.engine"),
                   "hindsight_api.engine.memory_engine": memory, "hindsight_api.engine.multi_llm": multi}
        env = {"HINDSIGHT_API_DATABASE_URL": "postgresql://u:db-secret-pass@h/db",
               "HINDSIGHT_CP_ACCESS_KEY": "admin-ui-secret-key"}
        out = io.StringIO()
        with mock.patch.dict(sys.modules, modules), mock.patch.dict(llm_probe.os.environ, env), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            asyncio.run(llm_probe.main())
        return out.getvalue()

    def test_environment_credentials_never_reach_the_output(self):
        class Broken:
            def __init__(self):
                raise RuntimeError("cannot connect to postgresql://u:db-secret-pass@h/db")
        out = self.run_probe_main(Broken)
        self.assertIn("cannot build the engine's LLM configuration", out)
        self.assertNotIn("db-secret-pass", out)

        class Failing:
            provider, model, api_key = "openai", "gpt-x", "sk-own-key-123"

            async def verify_connection(self):
                raise RuntimeError("refused with admin-ui-secret-key and sk-own-key-123")

            async def cleanup(self):
                pass

        class Engine:
            def __init__(self):
                for _, attribute in llm_probe.SLOTS:
                    setattr(self, attribute, Failing())
        out = self.run_probe_main(Engine)
        self.assertIn('"status": "failed"', out)
        self.assertNotIn("admin-ui-secret-key", out)
        self.assertNotIn("sk-own-key-123", out)

    def test_log_lines_are_redacted(self):
        import logging
        record = logging.LogRecord("x", logging.WARNING, __file__, 1, "quota for %s: %s", ("m", "key sk-log-secret-1"),
                                   None)
        llm_probe.RedactLogs(["sk-log-secret-1"]).filter(record)
        self.assertEqual(record.getMessage(), "quota for m: key <redacted>")

    def test_quota_logged_by_the_provider_is_a_warning(self):
        """Codex logs an exhausted quota and returns instead of raising (codex_llm.py:563-566)."""
        import asyncio
        import logging

        class Logging:
            async def verify_connection(self):
                logging.getLogger("hindsight_api.engine.providers.codex_llm").warning(
                    "Codex LLM quota exhausted for gpt-test, continuing startup: Error code: 429")
        self.assertEqual(asyncio.run(llm_probe.verify(Logging(), []))[0], "quota")

    def test_failed_cleanup_is_reported(self):
        import asyncio
        import contextlib
        import io

        class Slot:
            async def cleanup(self):
                raise RuntimeError("close failed")
        engine = type("E", (), {attr: Slot() for _, attr in llm_probe.SLOTS})()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            asyncio.run(llm_probe.engine_cleanup(engine))
        self.assertIn("cleanup of the default LLM failed: RuntimeError", err.getvalue())

    def test_against_the_pinned_engine_package(self):
        """Primary passes, an unreachable failover member fails on its own (needs hindsight_api at the pin)."""
        try:
            importlib.import_module("hindsight_api.engine.memory_engine")
        except ImportError as e:
            self.skipTest(f"hindsight_api not importable ({e})")
        import os
        import subprocess
        import sys
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/tmp"),
               "HINDSIGHT_API_LLM_PROVIDER": "mock", "HINDSIGHT_API_LLM_MODEL": "mock-model",
               "HINDSIGHT_API_LLM_STRATEGY": '{"mode":"failover"}',
               "HINDSIGHT_API_LLM_1_PROVIDER": "openai", "HINDSIGHT_API_LLM_1_MODEL": "gpt-x",
               "HINDSIGHT_API_LLM_1_API_KEY": "sk-test-member-key-123", "HINDSIGHT_API_LLM_1_BASE_URL": "http://127.0.0.1:9/v1",
               "HINDSIGHT_API_LLM_1_MAX_RETRIES": "0",
               "HINDSIGHT_API_VLM_PROVIDER": "openai", "HINDSIGHT_API_VLM_MODEL": "gpt-vision",
               "HINDSIGHT_API_VLM_API_KEY": "sk-test-vision-key-456", "HINDSIGHT_API_VLM_BASE_URL": "http://127.0.0.1:9/v1",
               "HINDSIGHT_API_EMBEDDINGS_PROVIDER": "openai", "HINDSIGHT_API_EMBEDDINGS_OPENAI_BASE_URL": "http://127.0.0.1:9/v1",
               "HINDSIGHT_API_EMBEDDINGS_OPENAI_API_KEY": "x", "HINDSIGHT_API_EMBEDDINGS_OPENAI_MODEL": "m",
               "HINDSIGHT_API_RERANKER_PROVIDER": "rrf", "HINDSIGHT_API_DATABASE_URL": "postgresql://u:p@127.0.0.1:9/db"}
        out = subprocess.run([sys.executable, "-I", "-"], input=Path(llm_probe.__file__).read_text(), env=env,
                             text=True, capture_output=True, timeout=600).stdout
        rows = [json.loads(line[len(llm_probe.PREFIX):]) for line in out.splitlines() if line.startswith(llm_probe.PREFIX)]
        self.assertEqual([(r["slot"], r["role"], r["provider"], r["status"]) for r in rows],
                         [("default", "primary", "mock", "ok"), ("default", "member 1", "openai", "failed"),
                          ("vision", "primary", "openai", "failed")])
        self.assertNotIn("sk-test-member-key-123", out)
        self.assertNotIn("sk-test-vision-key-456", out)


if __name__ == "__main__":
    unittest.main()
