"""The operations core (guide Phase 7.1): structured runs, confirmations, the install lock, the change log."""
import contextlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli import core
from synedara_cli.settings import Install

from .support import PLUGIN_VERSION, REPO, healthy_inspect, result, starts
from .test_ops_hardening import creates_destination
from .test_cli_lifecycle import InstallHarness, run_cli

CLI = REPO / "ops" / "synedara"


class StructuredRunTest(InstallHarness):
    """core.run: the same command functions, structured input and result, no terminal."""

    def run_core(self, command, options=None, **request):
        events = []
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            outcome = core.run({"command": command, "options": options or {}, "runtime_dir": str(self.runtime),
                                **request}, runner=self.runner, progress=events.append)
        self.assertEqual(out.getvalue() + err.getvalue(), "", "a structured run printed to the terminal")
        return outcome, events

    def test_configure_from_code(self):
        self.assertEqual(self.install()[0], 0)
        outcome, events = self.run_core(["configure"], {"bank": ["test-c=third"], "remove_bank": ["test-b"]})
        self.assertEqual(outcome["outcome"], "ok", outcome)
        self.assertEqual(outcome["exit_code"], 0)
        self.assertIn("banks.json", outcome["changed"])
        self.assertIn("settings.env", outcome["changed"])
        self.assertIn("bank test-c: created", outcome["changed"])
        texts = [e["text"] for e in events if e["event"] == "line"]
        self.assertIn("Configured.", texts)
        self.assertEqual(self.engine.banks["test-c"], {"config": {"reflect_mission": "third"}})

    def test_files_an_operation_wrote_are_in_the_result(self):
        self.assertEqual(self.install()[0], 0)
        self.runner.on(starts("docker", "cp"), creates_destination)
        outcome, _ = self.run_core(["bank", "export-data"], {"bank_id": "test-a"})
        self.assertEqual(outcome["outcome"], "ok", outcome)
        [archive] = outcome["files"]
        self.assertEqual(archive["kind"], "bank-archive")
        self.assertEqual(Path(archive["path"]).parent.parent, self.runtime / "backups")
        self.engine.webhooks["test-a"] = [{"id": "00000000-0000-0000-0000-000000000001", "bank_id": "test-a",
                                           "url": "https://hooks.synedara.test/path-secret", "enabled": True,
                                           "event_types": ["consolidation.completed"],
                                           "http_config": {"method": "POST", "timeout_seconds": 30,
                                                           "headers": {"X-Token": "header-secret-value"}, "params": {}}}]
        target = self.runtime / "console-entry.json"
        outcome, _ = self.run_core(["bank", "export"], {"bank_ids": ["test-a"], "out": str(target), "masked": True})
        self.assertEqual(outcome["outcome"], "ok", outcome)
        self.assertEqual(outcome["files"], [{"kind": "banks-entry-masked", "path": str(target)}])
        plain = self.runtime / "plain-entry.json"
        outcome, _ = self.run_core(["bank", "export"], {"bank_ids": ["test-a"], "out": str(plain)})
        self.assertEqual(outcome["files"], [{"kind": "banks-entry", "path": str(plain)}])  # never offered for download
        self.assertNotIn("header-secret-value", target.read_text())
        self.assertNotIn("path-secret", target.read_text())
        self.assertIn("<redacted", target.read_text())
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)

    def test_findings_are_structured(self):
        self.assertEqual(self.install()[0], 0)
        self.runner.on(starts("docker", "inspect"), healthy_inspect(labels={}))
        outcome, _ = self.run_core(["check"])
        levels = {f["level"] for f in outcome["findings"]}
        self.assertTrue(levels <= {"OK", "INFO", "WARNING", "FAIL"}, levels)
        self.assertIn("FAIL", levels)
        self.assertEqual(outcome["exit_code"], 1)
        self.assertEqual(outcome["outcome"], "failed")

    def test_an_unconfirmed_question_is_reported_and_never_read(self):
        self.assertEqual(self.install()[0], 0)
        source = Path(self.tmp.name, "backup")
        source.mkdir()
        (source / "engine.zip").write_bytes(b"zip")
        with mock.patch("sys.stdin") as stdin, mock.patch("builtins.input", side_effect=AssertionError("read")):
            stdin.isatty.return_value = True
            outcome, _ = self.run_core(["restore"], {"source": str(source)})
        self.assertEqual(outcome["outcome"], "declined")
        self.assertEqual(outcome["exit_code"], 2)
        self.assertEqual([c["key"] for c in outcome["confirmations"]], ["restore"])
        self.assertFalse(outcome["confirmations"][0]["confirmed"])
        self.assertIn("REPLACES the current data", outcome["confirmations"][0]["question"])
        self.assertEqual(self.runner.commands("docker", "cp"), [])  # nothing restored

    def test_a_confirmed_key_proceeds(self):
        self.assertEqual(self.install()[0], 0)
        source = Path(self.tmp.name, "backup")
        source.mkdir()
        (source / "engine.zip").write_bytes(b"zip")
        outcome, _ = self.run_core(["restore"], {"source": str(source)}, confirm=["restore"])
        self.assertEqual(outcome["outcome"], "ok", outcome)
        self.assertTrue(outcome["confirmations"][0]["confirmed"])
        self.assertTrue(any("hindsight-admin" in c and "restore" in c for c in self.runner.commands("docker", "exec")))

    def test_unknown_option_refused(self):
        self.assertEqual(self.install()[0], 0)
        outcome, _ = self.run_core(["configure"], {"no_such_option": True})
        self.assertEqual(outcome["outcome"], "invalid")
        self.assertEqual(outcome["exit_code"], 2)
        self.assertIn("no_such_option", outcome["error"])

    def test_an_error_is_a_result(self):
        outcome, _ = self.run_core(["configure"], {"bank": ["x=y"]})  # no install yet
        self.assertEqual(outcome["outcome"], "failed")
        self.assertEqual(outcome["exit_code"], 1)
        self.assertIn("no install", outcome["error"])


    def test_options_map_onto_the_parser_whatever_their_order(self):
        from synedara_cli.main import parser
        p = parser()
        args = p.parse_args(core._build_argv(p, {"command": ["bank", "import-data"],
                                                 "options": {"archive": "/x/a.zip", "bank_id": "b1"}}))
        self.assertEqual((args.bank_id, args.archive), ("b1", "/x/a.zip"))
        args = p.parse_args(core._build_argv(p, {"command": ["bank", "delete"], "options": {"bank_id": "--yes"}}))
        self.assertEqual((args.bank_id, args.yes), ("--yes", False))  # a value is never read as an option
        args = p.parse_args(core._build_argv(p, {"command": ["configure"], "options": {"bank": ["-a=b"]}}))
        self.assertEqual(args.bank, ["-a=b"])
        args = p.parse_args(core._build_argv(p, {"command": ["install"], "options": {"schedule": False}}))
        self.assertIs(args.schedule, False)

    def test_malformed_requests_are_invalid(self):
        for request in ({"command": ["status"], "runtime_dir": 5}, {"command": ["status"], "confirm": "restore"},
                        {"command": ["status"], "wait_seconds": float("nan")}, {"command": ["status"], "source": "x"},
                        {"command": ["bank"]}, {"command": ["install", "--help"]}, ["status"]):
            outcome, _ = self.run_core_raw(request)
            self.assertEqual((outcome["outcome"], outcome["exit_code"]), ("invalid", 2), request)

    def run_core_raw(self, request):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            outcome = core.run(request, runner=self.runner)
        self.assertEqual(out.getvalue() + err.getvalue(), "")
        return outcome, None

    def test_a_missing_typed_id_is_a_declined_confirmation(self):
        self.assertEqual(self.install()[0], 0)
        outcome, _ = self.run_core(["bank", "delete"], {"bank_id": "test-b"}, confirm=["bank-delete"])
        self.assertEqual(outcome["outcome"], "declined")
        self.assertIn({"key": "bank-delete-id", "confirmed": False},
                      [{k: c[k] for k in ("key", "confirmed")} for c in outcome["confirmations"]])
        self.assertIn("test-b", self.engine.banks)

    def test_bank_previews_are_structured(self):
        self.assertEqual(self.install()[0], 0)
        outcome, _ = self.run_core(["bank", "delete"], {"bank_id": "test-b", "preview": True})
        self.assertEqual(outcome["preview"], ["bank test-b: removed from the list, then deleted with all its data "
                                              "(a data export is taken first)"])

    def test_an_unexpected_failure_is_a_result(self):
        self.assertEqual(self.install()[0], 0)
        with mock.patch("synedara_cli.lifecycle.cmd_status", side_effect=RuntimeError("boom")):
            from synedara_cli.main import parser
            outcome = core.run({"command": ["status"], "runtime_dir": str(self.runtime)}, runner=self.runner,
                               parser=parser())
        self.assertEqual((outcome["outcome"], outcome["exit_code"]), ("failed", 1))
        self.assertIn("RuntimeError: boom", outcome["error"])

class RunJsonTest(unittest.TestCase):
    """`ops/synedara run-json`: one request on stdin, JSON-line events, the result last."""

    def call(self, text):
        done = subprocess.run([sys.executable, str(CLI), "run-json"], input=text, capture_output=True, text=True,
                              timeout=60)
        rows = [json.loads(line) for line in done.stdout.splitlines()]
        return done, rows

    def test_end_to_end(self):
        done, rows = self.call(json.dumps({"command": ["client", "version"]}))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(rows[-1]["event"], "result")
        self.assertEqual(rows[-1]["outcome"], "ok")
        self.assertIn({"event": "line", "stream": "out", "text": PLUGIN_VERSION},
                      [{k: r[k] for k in ("event", "stream", "text")} for r in rows[:-1]])

    def test_a_bad_request_is_refused(self):
        for text in ("not json", json.dumps({"command": "version"}), json.dumps({"options": {}})):
            done, rows = self.call(text)
            self.assertEqual(done.returncode, 2, text)
            self.assertEqual(rows[-1]["outcome"], "invalid", text)


    def test_help_never_reaches_the_event_stream(self):
        done, rows = self.call(json.dumps({"command": ["install", "--help"]}))
        self.assertEqual(rows[-1]["outcome"], "invalid")
        self.assertEqual(len(rows), 1)  # every line of stdout is a JSON event


class LockTest(InstallHarness):
    def test_a_second_change_fails_naming_the_running_operation(self):
        self.assertEqual(self.install()[0], 0)
        install = Install(self.runtime)
        with core.InstallLock(install, "upgrade", source="console", wait=0):
            outcome = core.run({"command": ["configure"], "options": {"bank": ["test-c="]},
                                "runtime_dir": str(self.runtime)}, runner=self.runner, progress=lambda e: None)
            self.assertEqual(outcome["outcome"], "failed")
            self.assertIn("upgrade", outcome["error"])
            self.assertIn(str(os.getpid()), outcome["error"])
            with mock.patch.object(core, "WAIT_WITHOUT_TERMINAL", 0.2):
                code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--bank", "test-c="],
                                         self.runner)
            self.assertEqual(code, 1)
            self.assertIn("upgrade", err)
        self.assertNotIn("test-c", self.engine.banks)

    def test_bank_adopt_waits_for_the_lock(self):
        self.assertEqual(self.install()[0], 0)
        before = (self.runtime / "banks.json").read_bytes()
        with core.InstallLock(Install(self.runtime), "configure", source="console", wait=0):
            outcome = core.run({"command": ["bank", "adopt"], "options": {"bank_id": "test-a"},
                                "runtime_dir": str(self.runtime)}, runner=self.runner, progress=lambda e: None)
        self.assertEqual(outcome["outcome"], "failed")
        self.assertIn("configure", outcome["error"])
        self.assertEqual((self.runtime / "banks.json").read_bytes(), before)

    def test_read_only_operations_are_not_blocked(self):
        self.assertEqual(self.install()[0], 0)
        with core.InstallLock(Install(self.runtime), "configure", source="cli", wait=0):
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "instructions"], self.runner)
        self.assertEqual(code, 0, err)

    def test_a_dead_holder_is_released(self):
        self.assertEqual(self.install()[0], 0)
        holder = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv[1]);"
             "from synedara_cli import core; from synedara_cli.settings import Install;"
             "core.InstallLock(Install(sys.argv[2]), 'guard', source='schedule', wait=0).__enter__();"
             "print('held', flush=True); time.sleep(60)", str(REPO / "ops"), str(self.runtime)],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        with self.assertRaises(core.SynedaraError) as held:
            core.InstallLock(Install(self.runtime), "configure", source="cli", wait=0).__enter__()
        self.assertIn("guard", str(held.exception))
        os.kill(holder.pid, signal.SIGKILL)
        holder.wait(10)
        messages = []
        with mock.patch.object(core, "info", messages.append):
            with core.InstallLock(Install(self.runtime), "configure", source="cli", wait=0):
                pass
        self.assertTrue(any("released" in m and "guard" in m for m in messages), messages)

    def test_a_waiting_change_runs_when_the_lock_is_free(self):
        self.assertEqual(self.install()[0], 0)
        install = Install(self.runtime)
        first = core.InstallLock(install, "guard", source="schedule", wait=0)
        first.__enter__()
        threading.Timer(0.3, first.__exit__, (None, None, None)).start()
        started = time.monotonic()
        with core.InstallLock(install, "configure", source="cli", wait=10):
            pass
        self.assertLess(time.monotonic() - started, 5)

    def test_a_lock_file_removed_while_waiting_is_never_shared(self):
        self.assertEqual(self.install()[0], 0)
        install = Install(self.runtime)
        first = core.InstallLock(install, "uninstall", source="cli", wait=0).__enter__()
        got = []
        waiter = threading.Thread(target=lambda: got.append(
            core.InstallLock(install, "configure", source="cli", wait=10).__enter__()))
        waiter.start()
        time.sleep(0.5)
        (self.runtime / ".lock").unlink()  # a purge removed the file the waiter is queued on
        first.__exit__(None, None, None)
        waiter.join(10)
        self.assertEqual(len(got), 1)
        with self.assertRaises(core.SynedaraError):  # the waiter holds the file that exists now
            core.InstallLock(install, "guard", source="schedule", wait=0).__enter__()
        got[0].__exit__(None, None, None)

    def test_waiting_is_announced_and_can_be_interrupted(self):
        self.assertEqual(self.install()[0], 0)
        install = Install(self.runtime)
        with core.InstallLock(install, "upgrade", source="cli", wait=0):
            messages = []
            with mock.patch.object(core, "warn", messages.append), \
                    mock.patch.object(core.time, "sleep", side_effect=KeyboardInterrupt):
                from synedara_cli.main import parser
                p = parser()
                outcome = core.execute(p, install, self.runner, p.parse_args(["configure", "--bank", "test-c="]),
                                       source="cli", wait=60)
            self.assertEqual((outcome.code, outcome.error), (130, "interrupted"))
            self.assertTrue(any("waiting for" in m and "upgrade" in m for m in messages), messages)
        with core.InstallLock(install, "configure", source="cli", wait=0):
            pass  # the interrupted waiter left nothing open that blocks

    def test_no_lock_and_no_log_without_an_install(self):
        missing = Path(self.tmp.name, "no-install")
        code, out, err = run_cli(["--runtime-dir", str(missing), "configure", "--bank", "x="], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("no install", err)
        self.assertFalse(missing.exists())

    def test_lock_file_is_private(self):
        self.assertEqual(self.install()[0], 0)
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime / ".lock").st_mode), 0o600)


class EnvFileTest(unittest.TestCase):
    def test_a_key_that_would_add_a_line_or_a_value_is_refused(self):
        import tempfile
        from synedara_cli.util import SynedaraError, write_env
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "secrets.env"
        for key in ("A=b\nSYNEDARA_TENANT_API_KEY", "A\rB", "A=B", "", "A B"):
            with self.assertRaises(SynedaraError, msg=repr(key)):
                write_env(path, {key: "v"})
            self.assertFalse(path.exists())


class ChangeLogTest(InstallHarness):
    def entries(self):
        path = self.runtime / "console" / "changes.jsonl"
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(path.parent).st_mode), 0o700)
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_every_change_is_logged_without_values(self):
        self.assertEqual(self.install()[0], 0)
        new = Path(self.tmp.name, "rotate.env")
        new.write_text("SYNEDARA_ADMIN_UI_KEY=a-new-admin-ui-key-value\n")
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--bank", "test-c=a mission text",
                                  "--secrets-file", str(new)], self.runner)
        self.assertEqual(code, 0, err)
        entries = self.entries()
        self.assertEqual([e["action"] for e in entries], ["install", "configure"])
        last = entries[-1]
        self.assertEqual(last["source"], "cli")
        self.assertEqual(last["outcome"], "ok")
        self.assertEqual(sorted(last["options"]), ["bank", "secrets_file"])
        self.assertIn("banks.json", last["changed"])
        self.assertIn("secrets.env", last["changed"])
        text = (self.runtime / "console" / "changes.jsonl").read_text()
        self.assertNotIn("a-new-admin-ui-key-value", text)
        self.assertNotIn("a mission text", text)
        for key in ("time", "user", "target", "exit_code"):
            self.assertIn(key, last)

    def test_schedule_runs_and_engine_side_changes_are_logged(self):
        self.assertEqual(self.install()[0], 0)
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "--source", "schedule", "guard"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.entries()[-1]["source"], "schedule")
        self.runner.on(starts("docker", "cp"), creates_destination)
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "bank", "delete", "test-b", "--yes",
                                  "--confirm-id", "test-b"], self.runner)
        self.assertEqual(code, 0, err)
        last = self.entries()[-1]
        self.assertEqual((last["action"], last["target"]), ("bank delete", ["test-b"]))
        self.assertIn("bank test-b: deleted", last["changed"])
        self.assertIn("bank test-b: removed from the list", last["changed"])

    def test_a_false_flag_is_recorded(self):
        self.assertEqual(self.install()[0], 0)
        self.assertIn("schedule", self.entries()[0]["options"])  # the harness installs with --no-schedule

    def test_a_console_run_is_logged_with_its_user(self):
        self.assertEqual(self.install()[0], 0)
        outcome = core.run({"command": ["configure"], "options": {"bank": ["test-c="]}, "source": "console",
                            "user": "admin", "runtime_dir": str(self.runtime)}, runner=self.runner)
        self.assertEqual(outcome["outcome"], "ok", outcome)
        last = self.entries()[-1]
        self.assertEqual((last["source"], last["user"], last["action"]), ("console", "admin", "configure"))

    def test_read_only_operations_are_not_logged(self):
        self.assertEqual(self.install()[0], 0)
        run_cli(["--runtime-dir", str(self.runtime), "instructions"], self.runner)
        self.assertEqual([e["action"] for e in self.entries()], ["install"])

    def test_a_failed_change_is_logged(self):
        self.assertEqual(self.install()[0], 0)
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--engine-setting", "PATH=/x"],
                                 self.runner)
        self.assertEqual(code, 1)
        last = self.entries()[-1]
        self.assertEqual((last["action"], last["outcome"], last["exit_code"]), ("configure", "failed", 1))


if __name__ == "__main__":
    unittest.main()
