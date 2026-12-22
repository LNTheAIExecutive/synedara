"""The bare install (guide Phase 7.3): no options, no questions, the Console started; completed by an install
with files from the setup wizard."""
import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli import lifecycle
from synedara_cli.settings import Install
from synedara_cli.util import read_env

from .support import TOKEN, healthy_inspect, result, starts
from .test_cli_lifecycle import InstallHarness, run_cli


class BareInstallTest(InstallHarness):
    def bare(self):
        with mock.patch("sys.stdin") as stdin, mock.patch("builtins.input", side_effect=AssertionError("asked")), \
                mock.patch.object(lifecycle.preflight, "run", return_value=[]) as preflight:
            stdin.isatty.return_value = True
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "install"], self.runner)
        return code, out, err, preflight

    def test_no_options_asks_nothing_and_starts_only_the_console(self):
        code, out, err, preflight = self.bare()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.runner.compose_actions(), [], "the bare install pulled or started the stack")
        self.assertEqual(self.runner.commands("crontab", "-"), [], "the bare install wrote a schedule")
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime / "secrets.env").st_mode), 0o600)
        self.assertIn("SYNEDARA_TENANT_API_KEY", read_env(self.runtime / "secrets.env"))
        self.assertTrue(json.loads((self.runtime / "state.json").read_text())["bare"])
        self.assertFalse((self.runtime / "banks.json").exists())
        self.assertEqual((self.console["enable"].call_count, self.console["start"].call_count), (1, 1))
        self.assertIn("/setup with this one-time code", out)
        self.assertIn("in the browser", out)
        settings = preflight.call_args.args[0]
        self.assertEqual((settings["SYNEDARA_AI"], settings["SYNEDARA_ACCESS"]), ("off", "local"))
        self.assertNotIn("Synedara Console", preflight.call_args.kwargs.get("skip", ()))

    def test_preflight_problems_stop_the_bare_install(self):
        with mock.patch.object(lifecycle.preflight, "run", return_value=["Synedara Console port 0.0.0.0:8754 is in use"]):
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "install"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("8754", err)
        self.assertFalse((self.runtime / "secrets.env").exists())
        self.assertEqual(self.console["start"].call_count, 0)

    def test_an_install_with_files_completes_it(self):
        self.assertEqual(self.bare()[0], 0)
        secrets = read_env(self.runtime / "secrets.env")
        started = lambda: any(a[:2] == ["up", "-d"] and "--remove-orphans" in a for a in self.runner.compose_actions())
        self.runner.on(starts("docker", "inspect", "synedara-gateway"),  # no stack until the install starts it
                       lambda args, kw: healthy_inspect() if started() else result(1, stderr="No such object"))
        with mock.patch.object(lifecycle.preflight, "run", return_value=[]) as preflight:
            code, out, err = self.install()  # files and options, no --reinstall; no stack yet
        self.assertEqual(code, 0, err)
        self.assertEqual(preflight.call_args.kwargs.get("skip"), ("Synedara Console",))
        self.assertFalse(preflight.call_args.kwargs.get("skip_ports"))
        self.assertNotIn("bare", {k for k, v in json.loads((self.runtime / "state.json").read_text()).items() if v})
        self.assertEqual(read_env(self.runtime / "secrets.env")["SYNEDARA_TENANT_API_KEY"], TOKEN)  # imported
        self.assertEqual(read_env(self.runtime / "secrets.env")["SYNEDARA_MCP_TOKEN"], secrets["SYNEDARA_MCP_TOKEN"])
        self.assertIn(["up", "-d", "--remove-orphans"], [a[:3] for a in self.runner.compose_actions()])
        code, out, err = self.install()  # a completed install is not completed twice
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)

    def test_a_failed_completion_can_be_applied_again(self):
        self.assertEqual(self.bare()[0], 0)
        wizard_files = self.runtime / "console" / "wizard-input"
        wizard_files.mkdir(parents=True)
        (wizard_files / "llm.env").write_text("HINDSIGHT_API_LLM_API_KEY=x\n")
        (self.runtime / "console" / "wizard-secrets.json").write_text("{}")
        with mock.patch.object(lifecycle, "verify", side_effect=lifecycle.SynedaraError("bank test-a: recall failed")):
            code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("install stopped at: verifying: bank test-a: recall failed", err)
        self.assertIn("Next: fix it, then run the same install again.", err)  # completing: no --reinstall needed
        with mock.patch.object(lifecycle, "verify", side_effect=lifecycle.SynedaraError("bank test-a: recall failed")), \
                mock.patch.object(lifecycle, "session", return_value=object()):  # the wizard's job
            code, out, err = self.install()
        self.assertIn("Next: fix it, then apply the setup again in the Synedara Console (its values are kept).", err)
        self.assertTrue(json.loads((self.runtime / "state.json").read_text())["bare"])  # the wizard stays
        self.assertTrue(wizard_files.exists())
        with mock.patch.object(lifecycle.preflight, "run", return_value=[]) as preflight:
            code, out, err = self.install()  # the stack of the failed attempt runs (inspect answers)
        self.assertEqual(code, 0, err)
        self.assertTrue(preflight.call_args.kwargs["skip_ports"])  # its own ports, not someone else's
        self.assertFalse(json.loads((self.runtime / "state.json").read_text())["bare"])
        self.assertFalse(wizard_files.exists())  # credential copies are not kept
        self.assertFalse((self.runtime / "console" / "wizard-secrets.json").exists())

    def test_a_console_that_does_not_start_leaves_the_completion_to_apply_again(self):
        self.assertEqual(self.bare()[0], 0)
        self.console["start"].side_effect = lifecycle.SynedaraError("port in use")
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("install stopped at: starting the Synedara Console: the Synedara Console did not start: "
                      "port in use", err)
        self.assertIn("Next: fix it, then run the same install again.", err)
        self.assertNotIn("the install is complete", err)
        self.assertTrue(json.loads((self.runtime / "state.json").read_text())["bare"])

    def compose_calls(self):
        return self.runner.commands("docker", "compose")

    def console_address(self):
        from synedara_console import service
        return service.address(Install(self.runtime))

    def test_status_before_the_setup_points_to_the_console(self):
        self.assertEqual(self.bare()[0], 0)
        before = len(self.compose_calls())
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "status"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("Synedara ", out)
        self.assertIn("the setup is not finished", out)
        self.assertIn(self.console_address(), out)
        self.assertNotIn("ERROR", err)
        self.assertEqual(len(self.compose_calls()), before, "status ran Compose without banks")

    def test_stack_commands_before_the_setup_point_to_the_console(self):
        self.assertEqual(self.bare()[0], 0)
        before = len(self.compose_calls())
        for command in ("up", "down"):
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), command], self.runner)
            self.assertEqual(code, 1, command)
            self.assertIn("the setup is not finished", err, command)
            self.assertIn(self.console_address(), err, command)
            self.assertNotIn("SYNEDARA_BANKS", err, command)
        self.assertEqual(len(self.compose_calls()), before, "Compose ran without banks")

    def test_uninstall_before_the_setup_removes_the_console_without_compose(self):
        self.assertEqual(self.bare()[0], 0)
        from synedara_console import service
        console_lines = service.lines(Install(self.runtime))
        self.runner.on(starts("crontab", "-l"), result(stdout="\n".join(["0 1 * * * other job", *console_lines]) + "\n"))
        before = len(self.compose_calls())
        with mock.patch("synedara_console.service.stop") as stop:
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "uninstall", "--yes"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertEqual(stop.call_count, 1)
        written = [c.kwargs.get("input_text") for c in self.runner.calls if c.args == ["crontab", "-"]]
        self.assertEqual(written[-1], "0 1 * * * other job\n")  # the Console's lines gone, others kept
        self.assertIn("no stack was set up", out)
        self.assertTrue(self.runtime.exists())
        with mock.patch("synedara_console.service.stop"):
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "uninstall", "--yes", "--purge", "--i-know"],
                                     self.runner)
        self.assertEqual(code, 0, err)
        self.assertFalse(self.runtime.exists())
        self.assertEqual(len(self.compose_calls()), before, "uninstall ran Compose without banks")

    def test_a_bare_install_is_not_repeated(self):
        self.assertEqual(self.bare()[0], 0)
        code, out, err, _ = self.bare()
        self.assertEqual(code, 1)
        self.assertIn("finish the setup in the Synedara Console", err)


if __name__ == "__main__":
    unittest.main()
