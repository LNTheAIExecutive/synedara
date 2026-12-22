"""`synedara llm providers|test` (guide Phase 7.3): the engine's own provider list and a connection test in a
throwaway container of the engine image, before the engine runs."""
import json
import os
import unittest
from pathlib import Path

from synedara_cli import llm_engine
from synedara_cli.settings import Install

from .support import FakeRunner, contains, has, result, runtime_dir, starts, write_settings

PROVIDERS = [{"name": "openai", "requires_key": True, "default_model": "gpt-4o-mini"},
             {"name": "ollama", "requires_key": False, "default_model": "gemma3:12b"}]


class LlmEngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = runtime_dir()
        self.runtime = Path(self.tmp.name) / "rt"
        self.runtime.mkdir()
        write_settings(self.runtime, {}, [{"id": "test-a"}])
        self.install = Install(self.runtime)
        self.image = self.install.settings()["SYNEDARA_ENGINE_IMAGE_PIN"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_providers_come_from_the_engine_image(self):
        runner = FakeRunner([(has("run", "--rm"), result(stdout=json.dumps(PROVIDERS) + "\n"))])
        self.assertEqual(llm_engine.providers(self.install, runner), PROVIDERS)
        run = runner.commands("docker", "run")[0]
        self.assertIn(self.image, run)
        self.assertIn("--network", run)
        self.assertEqual(run[run.index("--network") + 1], "none")
        self.assertEqual(runner.commands("docker", "pull"), [])  # the image is there (inspect answered 0)

    def test_a_missing_image_is_pulled_first(self):
        runner = FakeRunner([(starts("docker", "image", "inspect"), result(1, stderr="No such image")),
                             (has("run", "--rm"), result(stdout=json.dumps(PROVIDERS) + "\n"))])
        llm_engine.providers(self.install, runner)
        self.assertEqual(runner.commands("docker", "pull"), [["docker", "pull", self.image]])

    def test_an_unreadable_answer_is_an_error(self):
        runner = FakeRunner([(has("run", "--rm"), result(stdout="Traceback ...\n"))])
        with self.assertRaises(llm_engine.SynedaraError) as e:
            llm_engine.providers(self.install, runner)
        self.assertIn("provider list", str(e.exception))

    def test_the_connection_test_keeps_credentials_off_the_command_line(self):
        env = Path(self.tmp.name, "llm.env")
        env.write_text("HINDSIGHT_API_LLM_API_KEY=a-credential-value\nHINDSIGHT_API_LLM_MODEL=m\n")
        env.chmod(0o600)
        row = {"slot": "default", "role": "primary", "provider": "openai", "model": "m", "status": "ok", "error": ""}
        runner = FakeRunner([(has("run", "--rm"), result(stdout="SYNEDARA-PROBE " + json.dumps(row) + "\n"))])
        rows = llm_engine.test(self.install, runner, "OpenAI", env)
        self.assertEqual(rows, [row])
        run = runner.commands("docker", "run")[0]
        self.assertNotIn("a-credential-value", " ".join(run))
        self.assertIn("--env-file", run)
        self.assertIn("HINDSIGHT_API_LLM_PROVIDER=openai", run)  # normalised once, lower case
        call = next(c for c in runner.calls if c.args[:2] == ["docker", "run"])
        self.assertIn("MemoryEngine", call.kwargs["input_text"])  # the probe goes in on stdin

    def test_verify_records_the_rows(self):
        import contextlib
        import io
        from synedara_cli.main import main
        row = {"slot": "default", "role": "primary", "provider": "openai", "model": "m", "status": "quota",
               "error": "RateLimitError: 429"}
        runner = FakeRunner([(has("exec", "-i", "synedara-engine"),
                              result(stdout="SYNEDARA-PROBE " + json.dumps(row) + "\n"))])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--runtime-dir", str(self.runtime), "llm", "verify"], runner=runner), 0)
        recorded = json.loads((self.runtime / "llm-verification.json").read_text())
        self.assertEqual(recorded["rows"], [row])
        self.assertIn("time", recorded)
        self.assertEqual(os.stat(self.runtime / "llm-verification.json").st_mode & 0o777, 0o600)
        self.assertIn("quota", out.getvalue())

    def test_the_provider_is_normalised_and_vision_settings_are_llm_settings(self):
        from synedara_cli.settings import LLM_PREFIXES, validate, validate_pass_through
        from synedara_cli.util import read_env
        repo = Path(__file__).resolve().parents[2]
        base = {**read_env(repo / "stack" / "images.env"), **read_env(repo / "stack" / "defaults.env")}
        settings = validate({**base, "SYNEDARA_AI": "on", "SYNEDARA_LLM_PROVIDER": " OpenAI "}, [{"id": "a"}])
        self.assertEqual(settings["SYNEDARA_LLM_PROVIDER"], "openai")
        validate_pass_through({"HINDSIGHT_API_VLM_MODEL": "m"}, LLM_PREFIXES, "LLM settings")  # no error

    def test_the_cli_prints_json(self):
        import contextlib
        import io
        from synedara_cli.main import main
        runner = FakeRunner([(has("run", "--rm"), result(stdout=json.dumps(PROVIDERS) + "\n"))])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--runtime-dir", str(self.runtime), "llm", "providers"], runner=runner), 0)
        self.assertEqual(json.loads(out.getvalue()), PROVIDERS)


if __name__ == "__main__":
    unittest.main()
