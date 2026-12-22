"""Operations hardening (guide 6.3): worker release after restore, install verification without side effects,
per-bank data commands, engine settings validation. Render and allowlist parts live in test_stack_render and
test_bank_allowlist."""
import ast
import inspect
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli import operations
from synedara_cli.settings import validate
from synedara_cli.stack import Stack
from synedara_cli.settings import REPO
from synedara_cli.util import Runner, SynedaraError

from .support import FakeRunner, healthy_inspect, result, starts
from .test_cli_lifecycle import InstallHarness
from .test_cli_operations import Base

WORKER_STATUS = """Processing tasks across 3 worker(s):

Worker: synedara-engine-worker-0 (1 task(s))
  0a1b2c3d  retain               bank=test-a  running=0:00:03  last_update=0:00:01 ago

Worker: old-host-worker (2 task(s))
  1a1b2c3d  consolidation        bank=test-a  running=3 days  last_update=3 days ago
  2a1b2c3d  retain               bank=test-b  running=3 days  last_update=3 days ago

Worker: unknown (1 task(s))
  3a1b2c3d  retain               bank=test-b  running=1:00:00  last_update=1:00:00 ago
"""


def creates_destination(args, kwargs):
    """`docker cp container:path host` creates the host file."""
    if ":" in args[2]:
        Path(args[3]).write_text("archive")
    return result(0)


class WorkerReleaseTest(Base):
    def runner(self):
        return FakeRunner([
            (starts("docker", "inspect"), healthy_inspect(image="engine@sha256:" + "2" * 64)),
            (starts("docker", "exec", "synedara-engine", "hindsight-admin", "worker-status"), result(stdout=WORKER_STATUS)),
            (starts("docker", "exec", "synedara-engine", "hindsight-admin", "decommission-worker"),
             result(stdout="Decommissioning worker 'old-host-worker' (schema: public)...\n"
                           "Released 2 task(s) from worker 'old-host-worker'\n")),
        ])

    def test_restore_releases_tasks_of_other_worker_ids(self):
        source = Path(tempfile.mkdtemp(dir=self.runtime))
        (source / "engine.zip").write_text("zip")
        runner = self.runner()
        code, out, err = self.cli("restore", str(source), "--yes", runner=runner)
        self.assertEqual(code, 0, err)
        released = runner.commands("docker", "exec", "synedara-engine", "hindsight-admin", "decommission-worker")
        self.assertEqual(released, [["docker", "exec", "synedara-engine", "hindsight-admin", "decommission-worker",
                                     "old-host-worker", "--yes"]])
        self.assertIn("old-host-worker (2 task(s))", out)
        self.assertIn("Released 2 task(s) from worker 'old-host-worker'", out)
        execs = runner.commands("docker", "exec")
        self.assertLess(execs.index(["docker", "exec", "synedara-engine", "hindsight-admin", "restore",
                                     "/tmp/synedara-restore.zip", "--yes"]),
                        execs.index(["docker", "exec", "synedara-engine", "hindsight-admin", "worker-status"]))
        # the restored archive is handed to the engine user
        self.assertIn(["docker", "exec", "--user", "0", "synedara-engine", "chown", "1000:1000",
                       "/tmp/synedara-restore.zip"], execs)

    def test_declined_release_changes_nothing(self):
        runner = self.runner()
        with mock.patch.object(operations, "confirm", return_value=False):
            released = operations.release_other_workers(Stack(self.install, runner), self.install.settings(), False)
        self.assertEqual(released, [])
        self.assertEqual(runner.commands("docker", "exec", "synedara-engine", "hindsight-admin", "decommission-worker"), [])

    def test_only_own_tasks(self):
        runner = FakeRunner([(starts("docker", "exec"), result(stdout="No processing tasks found\n"))])
        self.assertEqual(operations.release_other_workers(Stack(self.install, runner), self.install.settings(), True), [])


class VerifyTest(InstallHarness):
    def writes(self, path_end):
        return [r for r in self.engine.requests if r[0] == "POST" and r[1].endswith(path_end)]

    def test_bank_with_data_gets_read_only_checks(self):
        self.engine.banks["test-a"] = {"config": {"reflect_mission": "Notes of team A"}}  # restored, as the file says
        self.engine.stats["test-a"] = {"total_documents": 12, "total_nodes": 340, "failed_operations": 0,
                                       "pending_operations": 0}
        code, out, err = self.install()
        self.assertEqual(code, 0, err)
        self.assertEqual([r[1] for r in self.writes("/memories")], ["/v1/default/banks/test-b/memories"])
        self.assertIn("bank test-a: holds data; read-only checks (stats, recall) OK", out)
        self.assertIn("bank test-b: empty; store and recall OK", out)
        self.assertEqual([r for r in self.engine.requests if r[0] == "DELETE"],
                         [("DELETE", "/v1/default/banks/test-b/documents/synedara-install-check", "", None)])

    def test_ai_on_verifies_the_provider_and_never_reflects(self):
        llm_env = Path(self.tmp.name, "llm.env")
        llm_env.write_text("HINDSIGHT_API_LLM_MODEL=test-model\n")
        with mock.patch.object(operations, "provider_results", return_value=[("OK", "LLM primary test-provider/m: verified")]) as check:
            code, out, err = self.install("--set", "SYNEDARA_AI=on", "--set", "SYNEDARA_LLM_PROVIDER=test-provider",
                                          "--llm-env", str(llm_env))
        self.assertEqual(code, 0, err)
        check.assert_called_once()
        self.assertEqual(self.writes("/reflect"), [])
        self.assertIn("LLM primary test-provider/m: verified", out)

    def install_ai_on(self):
        llm_env = Path(self.tmp.name, "llm.env")
        llm_env.write_text("HINDSIGHT_API_LLM_MODEL=test-model\n")
        llm_env.chmod(0o600)
        with mock.patch.object(operations, "provider_results", return_value=[("OK", "LLM verified")]):
            return self.install("--set", "SYNEDARA_AI=on", "--set", "SYNEDARA_LLM_PROVIDER=test-provider",
                                "--llm-env", str(llm_env))

    def test_ai_on_a_rewritten_fact_with_the_code_passes(self):
        # As observed live: the LLM keeps the code but not the wording.
        def extract(content):
            codes = re.findall(r"\b[0-9a-f]{12}\b", content)
            return [f"Synedara install check recorded verification code {codes[-1]}. | When: 2026-11-26"] if codes else []
        self.engine.extract = extract
        code, out, err = self.install_ai_on()
        self.assertEqual(code, 0, err)
        self.assertIn("bank test-a: empty; store and recall OK", out)
        self.assertIn("bank test-b: empty; store and recall OK", out)
        for bank in ("test-a", "test-b"):
            self.assertEqual(self.engine.docs[bank], {})
            self.assertEqual(self.engine.facts[bank], {})

    def test_ai_on_no_fact_extracted_names_the_llm_step(self):
        self.engine.extract = lambda content: []  # as observed live: "Extract facts: 0 facts"
        code, out, err = self.install_ai_on()
        self.assertEqual(code, 1)
        self.assertIn("bank test-a: stored a test memory but recall did not return it", err)
        self.assertIn("the engine's LLM extracts facts from it first", err)
        self.assertIn("docker logs synedara-engine", err)
        self.assertEqual(self.engine.docs["test-a"], {})  # deleted also when the check fails

    def test_the_test_memory_is_a_sentence_with_a_unique_code(self):
        self.assertEqual(self.install()[0], 0)
        contents = [item["content"] for item in
                    (body["items"][0] for m, p, _, body in self.engine.requests if p.endswith("/memories") and m == "POST")]
        self.assertEqual(len(contents), 2)
        for content in contents:
            self.assertRegex(content, r"^The Synedara install check on \d{4}-\d{2}-\d{2} recorded the verification "
                                      r"code [0-9a-f]{12}\.$")
        self.assertNotEqual(contents[0][-13:], contents[1][-13:])

    CHECK = "synedara-install-check"

    def test_a_failed_store_names_the_bank_and_the_cause(self):
        self.engine.fail_documents = {self.CHECK}
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("bank test-a: storing the test memory failed", err)
        self.assertIn("HTTP 500", err)
        self.assertIn("no test document was stored", err)
        self.assertIn(("DELETE", "/v1/default/banks/test-a/documents/synedara-install-check", "", None),
                      self.engine.requests)

    def test_a_store_that_fails_after_the_engine_stored_it_is_still_deleted(self):
        self.engine.fail_after_store = {self.CHECK}
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("bank test-a: storing the test memory failed", err)
        self.assertIn("test document deleted", err)
        self.assertEqual(self.engine.docs["test-a"], {})

    def test_a_delete_answered_without_a_body_counts_as_deleted(self):
        self.engine.fail_after_store = {self.CHECK}
        self.engine.empty_delete_answer = True  # 204, no body
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("test document deleted", err)
        self.assertNotIn("no test document was stored", err)

    def test_a_test_document_that_cannot_be_deleted_is_reported_by_id(self):
        self.engine.fail_deletes = {("document", self.CHECK)}
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("bank test-a: the test document synedara-install-check could not be deleted", err)
        self.assertIn("HTTP 500", err)


class BankDataTest(Base):
    def runner(self):
        return FakeRunner([(starts("docker", "cp"), creates_destination),
                           (starts("docker", "exec", "-e", "HINDSIGHT_API_RERANKER_PROVIDER=rrf", "synedara-engine",
                                   "hindsight-admin", "import-bank"),
                            result(stdout="Imported bank 'test-b': 3 doc(s), 40 fact(s)\n"))])

    def test_export_data(self):
        runner = self.runner()
        out_file = self.runtime / "a.zip"
        code, out, err = self.cli("bank", "export-data", "test-a", "--out", str(out_file), runner=runner)
        self.assertEqual(code, 0, err)
        export = runner.commands("docker", "exec")[0]
        path = export[-1]  # its own path per run: export-data takes no lock and may run beside a delete
        self.assertRegex(path, r"^/tmp/synedara-bank-[0-9a-f]{32}\.zip$")
        self.assertEqual(export, ["docker", "exec", "synedara-engine", "hindsight-admin", "export-bank", "--bank",
                                  "test-a", "--output", path])
        self.assertEqual(runner.commands("docker", "cp"), [["docker", "cp", f"synedara-engine:{path}", str(out_file)]])
        self.assertEqual(runner.commands("docker", "exec")[-1], ["docker", "exec", "synedara-engine", "rm", "-f", path])
        self.assertNotEqual(path, self.runner_path_of_another_run())
        self.assertEqual(stat.S_IMODE(os.stat(out_file).st_mode), 0o600)
        code, out, err = self.cli("bank", "export-data", "test-a", runner=self.runner())
        self.assertEqual(code, 0, err)
        written = Path(out.split("written: ")[1].strip())
        self.assertEqual(written.parent.parent, self.runtime / "backups")

    def runner_path_of_another_run(self):
        runner = self.runner()
        self.cli("bank", "export-data", "test-a", "--out", str(self.runtime / "b.zip"), runner=runner)
        return runner.commands("docker", "exec")[0][-1]

    def test_export_data_needs_a_listed_bank(self):
        runner = self.runner()
        code, out, err = self.cli("bank", "export-data", "test-unlisted", runner=runner)
        self.assertEqual(code, 1)
        self.assertIn("not on the list", err)
        self.assertEqual(runner.commands("docker", "exec"), [])

    def archive(self):
        path = self.runtime / "in.zip"
        path.write_text("zip")
        os.chmod(path, 0o600)
        return path

    def test_import_into_an_empty_listed_bank(self):
        runner = self.runner()
        code, out, err = self.cli("bank", "import-data", "test-b", str(self.archive()), runner=runner)
        self.assertEqual(code, 1)
        self.assertIn("needs confirmation", err)
        self.assertIn("test-b", self.engine.banks)
        self.assertEqual(runner.commands("docker"), [])
        runner = self.runner()
        code, out, err = self.cli("bank", "import-data", "test-b", str(self.archive()), "--yes", runner=runner)
        self.assertEqual(code, 0, err)
        execs = [c[3:5] if c[2] == "synedara-engine" else c[2:6] for c in runner.commands("docker", "exec")]
        self.assertEqual(execs[0], ["hindsight-admin", "export-bank"])            # saved first
        self.assertIn(["--user", "0", "synedara-engine", "chown"], execs)        # archive handed to the engine user
        # The import starts a second engine in the container; it ranks nothing, so it loads no reranker model
        # (an intermittent hang while loading it, found in the SYN-34 live run).
        imported = runner.commands("docker", "exec", "-e", "HINDSIGHT_API_RERANKER_PROVIDER=rrf", "synedara-engine",
                                   "hindsight-admin", "import-bank")
        self.assertEqual(len(imported), 1)
        self.assertRegex(imported[0][8], r"^/tmp/synedara-bank-[0-9a-f]{32}\.zip$")
        self.assertEqual(imported[0][:8] + imported[0][9:], [
            "docker", "exec", "-e", "HINDSIGHT_API_RERANKER_PROVIDER=rrf", "synedara-engine", "hindsight-admin",
            "import-bank", "--archive", "--target-bank", "test-b"])
        deletes = [r for r in self.engine.requests if r[0] == "DELETE"]
        self.assertEqual(deletes, [("DELETE", "/v1/default/banks/test-b", "", None)])
        self.assertIn("Imported bank 'test-b'", out)
        self.assertIn("saved first", out)

    def test_import_refusals(self):
        code, out, err = self.cli("bank", "import-data", "test-z", str(self.archive()), "--yes", runner=self.runner())
        self.assertEqual(code, 1)
        self.assertIn("synedara configure --bank test-z", err)
        code, out, err = self.cli("bank", "import-data", "test-a", str(self.runtime / "missing.zip"), "--yes",
                                  runner=self.runner())
        self.assertEqual(code, 1)
        self.assertIn("no such archive", err)
        self.engine.stats["test-a"] = {"total_documents": 1, "total_nodes": 5}
        runner = self.runner()
        code, out, err = self.cli("bank", "import-data", "test-a", str(self.archive()), "--yes", runner=runner)
        self.assertEqual(code, 1)
        self.assertIn("already holds data", err)
        self.assertEqual(runner.commands("docker"), [])
        self.assertEqual([r for r in self.engine.requests if r[0] == "DELETE"], [])

    def test_repair(self):
        code, out, err = self.cli("bank", "repair", "test-z", runner=self.runner())
        self.assertEqual(code, 1)
        self.assertIn("not on the list", err)
        runner = FakeRunner([(starts("docker", "exec"), result(stdout="Done: 1 bank(s) scanned, 3 already present, 0 created, 0 dropped, "
                                                             "0 to-create (dry-run), 0 to-drop (dry-run), 0 failed\n"))])
        code, out, err = self.cli("bank", "repair", "test-a", "--dry-run", runner=runner)
        self.assertEqual(code, 0, err)
        self.assertEqual(runner.commands("docker", "exec"), [["docker", "exec", "synedara-engine", "hindsight-admin",
                                                              "repair-bank", "--bank", "test-a", "--dry-run"]])
        self.assertIn("3 already present", out)
        failing = FakeRunner([(starts("docker", "exec"), result(1, stdout="Done: 1 bank(s) scanned, 2 already present, "
                                                                      "0 created, 0 dropped, 0 to-create (dry-run), "
                                                                      "0 to-drop (dry-run), 1 failed\n",
                                                                stderr="Failed indexes (dropped, retry with a re-run): "
                                                                       "idx_world\n"))])
        code, out, err = self.cli("bank", "repair", "test-a", runner=failing)
        self.assertEqual(code, 1)
        self.assertIn("1 failed", out)  # the totals stay visible when an index fails
        self.assertIn("idx_world", out + err)


class SettingsTest(unittest.TestCase):
    def test_engine_settings_validated(self):
        from synedara_cli.settings import Install
        base = {**Install("/nonexistent").pins(), **Install("/nonexistent").defaults()}
        banks = [{"id": "test-a"}]
        validate(base, banks)
        for key, value, text in (("SYNEDARA_ENGINE_WORKER_ID", "bad id", "SYNEDARA_ENGINE_WORKER_ID"),
                                 ("SYNEDARA_ENGINE_HEALTH_INTERVAL", "30", "duration"),
                                 ("SYNEDARA_ENGINE_HEALTH_START_PERIOD", "soon", "duration"),
                                 ("SYNEDARA_ENGINE_HEALTH_RETRIES", "0", "at least 1"),
                                 ("SYNEDARA_GATEWAY_HEALTH_INTERVAL", "often", "duration"),
                                 ("SYNEDARA_EMBEDDINGS_HEALTH_START_PERIOD", "20", "duration"),
                                 ("SYNEDARA_AUTH_HEALTH_RETRIES", "x", "at least 1"),
                                 ("SYNEDARA_CLIENT_SURVEY_REFRESH_COMMITS", "-1", "whole number")):
            with self.subTest(key=key):
                with self.assertRaisesRegex(SynedaraError, text):
                    validate({**base, key: value}, banks)


if __name__ == "__main__":
    unittest.main()


class RunnerTimeoutTest(unittest.TestCase):
    """Every external command has a finite timeout; a timeout names the command and the next action."""

    def test_the_default_timeout_is_finite(self):
        default = inspect.signature(Runner.run).parameters["timeout"].default
        self.assertIsInstance(default, (int, float))
        self.assertGreater(default, 0)

    def test_a_timeout_names_the_command_and_what_to_do(self):
        with self.assertRaises(SynedaraError) as e:
            Runner().run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.3)
        self.assertIn("did not finish within 0.3 s", str(e.exception))
        self.assertIn("run the operation again", str(e.exception))

    def test_a_docker_timeout_points_at_the_daemon(self):
        with mock.patch("synedara_cli.util.subprocess.run",
                        side_effect=subprocess.TimeoutExpired(["docker", "inspect", "x"], 300)):
            with self.assertRaises(SynedaraError) as e:
                Runner().run(["docker", "inspect", "synedara-engine"])
        self.assertIn("docker inspect synedara-engine did not finish within 300 s", str(e.exception))
        self.assertIn("docker info", str(e.exception))

    def test_no_call_turns_the_timeout_off(self):
        found = []
        for folder in ("ops/synedara_cli", "ops/synedara_console"):
            for path in sorted((REPO / folder).glob("*.py")):
                for node in ast.walk(ast.parse(path.read_text())):
                    if isinstance(node, ast.keyword) and node.arg == "timeout" and \
                            isinstance(node.value, ast.Constant) and node.value.value is None:
                        found.append(f"{path.name}:{node.value.lineno}")
        self.assertEqual(found, [])
