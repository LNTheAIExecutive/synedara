"""install, configure, status, uninstall with a fake Docker and a stub engine."""
import contextlib
import io
import hashlib
import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli import lifecycle, main as cli
from synedara_cli.settings import Install
from synedara_cli.stack import Stack
from synedara_cli.util import SynedaraError, read_env, write_env

from .support import (TOKEN, FakeRunner, StubEngine, contains, has, healthy_inspect, result, runtime_dir,
                      secrets_in, starts)

WEIGHTS = "sha256:" + "ab" * 32


def docker_rules():
    return [
        (starts("docker", "inspect"), healthy_inspect()),
        (contains("init.sh"), result(stdout=f"weights {WEIGHTS}\n")),
        (starts("crontab", "-l"), result(1, stderr="no crontab for user")),
        (starts("docker", "compose", "version"), result(stdout="5.6.1")),
    ]


def run_cli(argv, runner):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv, runner=runner)
    return code, out.getvalue(), err.getvalue()


class InstallHarness(unittest.TestCase):
    """A runtime directory, a fake Docker and a stub engine; `install()` runs the CLI against them."""

    def setUp(self):
        self.engine = StubEngine()
        self.tmp = runtime_dir()
        self.runtime = Path(self.tmp.name) / "rt"
        self.runner = FakeRunner(docker_rules())
        patcher = mock.patch.object(lifecycle.preflight, "run", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        # The checkout's pins, with the weights digest SYN-32 records; settings.env never holds them.
        self.pins = {**read_env(Path(lifecycle.REPO, "stack/images.env")), "SYNEDARA_EMBEDDINGS_MODEL_DIGEST": WEIGHTS}
        patcher = mock.patch("synedara_cli.settings.Install.pins", autospec=True, side_effect=lambda _: dict(self.pins))
        patcher.start()
        self.addCleanup(patcher.stop)
        # The Synedara Console is started by install (guide 7.0); here it is recorded, not run.
        self.console, self.order = {}, []
        for name in ("enable", "start"):
            patcher = mock.patch(f"synedara_console.service.{name}",
                                 side_effect=lambda *a, _name=name, **k: self.order.append(_name))
            self.console[name] = patcher.start()
            self.addCleanup(patcher.stop)
        # The CLI reaches the engine through the LAN listener: point it at the stub.
        self.secrets = Path(self.tmp.name, "import.env")
        self.secrets.write_text(f"SYNEDARA_TENANT_API_KEY={TOKEN}\n")

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def install(self, *extra, pins_digest=WEIGHTS):
        self.pins["SYNEDARA_EMBEDDINGS_MODEL_DIGEST"] = pins_digest
        return run_cli(["--runtime-dir", str(self.runtime), "install", "--no-schedule",
                        "--set", f"SYNEDARA_LAN_PORT={self.engine.port}",
                        "--bank", "test-a=Notes of team A", "--bank", "test-b=",
                        "--secrets-file", str(self.secrets), *extra], self.runner)


class InstallTest(InstallHarness):
    def test_install_end_to_end(self):
        code, out, err = self.install()
        self.assertEqual(code, 0, err)
        # files: private, outside git
        for name in ("settings.env", "secrets.env", "banks.json", "engine.env", "state.json"):
            mode = stat.S_IMODE(os.stat(self.runtime / name).st_mode)
            self.assertEqual(mode, 0o600, name)
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime).st_mode), 0o700)
        secrets = read_env(self.runtime / "secrets.env")
        self.assertEqual(secrets["SYNEDARA_TENANT_API_KEY"], TOKEN)  # imported, not generated
        self.assertEqual(secrets_in(out + err, secrets), [], "a secret was printed")
        self.assertEqual(read_env(self.runtime / "settings.env")["SYNEDARA_BANKS"], "test-a,test-b")
        # order of the stack steps
        actions = [a[:3] for a in self.runner.compose_actions()]
        self.assertEqual(actions, [["pull"], ["up", "-d", "embeddings"], ["up", "-d", "--remove-orphans"]]
                         + ([["restart", "mcp"]] if getattr(self, "ONLINE", False) else []))  # after a new realm
        init = self.runner.commands("docker", "exec")[0]
        self.assertIn(f"SYNEDARA_EMBEDDINGS_MODEL_DIGEST={WEIGHTS}", init)
        self.assertIn("SYNEDARA_EMBEDDINGS_CPUS=2", init)
        # banks with missions, verified by a store and recall each, test document removed
        self.assertEqual(self.engine.banks, {"test-a": {"config": {"reflect_mission": "Notes of team A"}},
                                             "test-b": {"config": {}}})
        for bank in ("test-a", "test-b"):
            self.assertIn(("POST", f"/v1/default/banks/{bank}/memories/recall"),
                          [(m, p) for m, p, _, _ in self.engine.requests])
            self.assertEqual(self.engine.docs[bank], {})
        state = json.loads((self.runtime / "state.json").read_text())
        self.assertEqual(state["embeddings_weights"], WEIGHTS)
        self.assertEqual(state["engine_image"], read_env(Path(lifecycle.REPO, "stack/images.env"))["SYNEDARA_ENGINE_IMAGE_PIN"])
        self.assertIn("Remaining manual steps", out)
        self.assertIn("NOT scheduled", out)
        self.assertEqual(self.runner.commands("crontab", "-"), [])

    def gateway_starting(self):
        """Compose starts the gateway once the engine is healthy: from `up` until the gateway's first passing health
        check, nothing answers."""
        checks = []

        def up(args, kwargs):
            self.engine.down = True
            checks.append(healthy_inspect(status="starting"))
            return result()

        def gateway(args, kwargs):
            if checks:
                return checks.pop()
            self.engine.down = False
            return healthy_inspect()
        self.runner.on(lambda a: a[:2] == ["docker", "compose"] and "up" in a and "--remove-orphans" in a, up)
        self.runner.on(starts("docker", "inspect", "synedara-gateway"), gateway)

    def test_the_engine_is_reached_once_the_gateway_serves(self):
        self.gateway_starting()
        code, out, err = self.install()
        self.assertEqual(code, 0, err)
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                  "SYNEDARA_LAN_URL=http://memory.synedara.test", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 0, err)

    def test_install_refuses_without_banks(self):
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "install", "--no-schedule"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("banks must not be empty", err)
        self.assertEqual(self.runner.compose_actions(), [])

    def test_install_refuses_unpinned_model_weights(self):
        self.runner.on(contains("init.sh"), result(3, stdout=f"weights {WEIGHTS}\n", stderr="no weights digest pinned"))
        code, out, err = self.install(pins_digest="UNRESOLVED")
        self.assertEqual(code, 1)
        self.assertIn("not pinned yet", err)
        self.assertIn(WEIGHTS, err)  # the digest to record is shown
        self.assertNotIn(["up", "-d", "--remove-orphans"], [a[:3] for a in self.runner.compose_actions()])

    def test_preflight_problems_stop_the_install(self):
        with mock.patch.object(lifecycle.preflight, "run", return_value=["the CPU does not report AVX2"]):
            code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("AVX2", err)
        self.assertFalse((self.runtime / "secrets.env").exists())

    def test_second_install_refused(self):
        self.assertEqual(self.install()[0], 0)
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)

    def test_schedule_on_request(self):
        code, out, err = self.install("--schedule")
        # --no-schedule from the helper comes first; argparse keeps the last
        self.assertEqual(code, 0, err)
        written = self.runner.commands("crontab", "-")
        self.assertEqual(len(written), 1)
        crontab = self.runner.calls[[c.args for c in self.runner.calls].index(written[0])].kwargs["input_text"]
        self.assertEqual(crontab.count("# synedara-managed"), 3)
        self.assertIn(" guard >> ", crontab)
        self.assertIn(" check >> ", crontab)
        self.assertIn(" alerts watch >> ", crontab)  # the LLM watch (guide Phase 8)

    def test_configure_adds_and_removes_banks(self):
        self.assertEqual(self.install()[0], 0)
        self.runner.calls.clear()
        self.engine.requests.clear()
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--bank", "test-c=third",
                                  "--remove-bank", "test-b"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertEqual(read_env(self.runtime / "settings.env")["SYNEDARA_BANKS"], "test-a,test-c")
        self.assertEqual(self.engine.banks["test-c"], {"config": {"reflect_mission": "third"}})
        self.assertIn("test-b", self.engine.banks)  # data kept
        self.assertIn("its data is kept", out)
        self.assertEqual([r for r in self.engine.requests if r[0] == "DELETE"], [])
        self.assertEqual([a[:3] for a in self.runner.compose_actions()], [["up", "-d", "--remove-orphans"]])

    def test_configure_applies_a_reviewed_change_only_to_the_banks_it_started_from(self):
        self.assertEqual(self.install()[0], 0)
        banks_file = self.runtime / "banks.json"
        reviewed = hashlib.sha256(banks_file.read_bytes()).hexdigest()
        self.assertEqual(run_cli(["--runtime-dir", str(self.runtime), "configure", "--remove-bank", "test-b"],
                                 self.runner)[0], 0)  # another change lands first
        before = banks_file.read_bytes()
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--bank", "test-c=third",
                                  "--if-banks-unchanged", reviewed], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("the banks changed after the preview", err)
        self.assertEqual(banks_file.read_bytes(), before)
        self.assertNotIn("test-c", self.engine.banks)
        current = hashlib.sha256(before).hexdigest()
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--bank", "test-c=third",
                                  "--if-banks-unchanged", current], self.runner)
        self.assertEqual(code, 0, err)
        self.assertIn("test-c", self.engine.banks)

    def test_configure_can_leave_bank_differences(self):
        self.assertEqual(self.install()[0], 0)
        self.engine.banks["test-a"]["config"]["reflect_mission"] = "edited in the admin UI"
        argv = ["--runtime-dir", str(self.runtime), "configure", "--set", "SYNEDARA_LAN_URL=http://memory.synedara.test"]
        code, out, err = run_cli(argv, self.runner)
        self.assertEqual(code, 2)  # without a terminal, a difference is never overwritten unasked
        self.assertIn("bank differences not applied", err)
        code, out, err = run_cli(argv + ["--leave-bank-diff", "--preview"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertIn("bank test-a: bank.reflect_mission: file", out)
        self.assertIn("(left as it is)", out)  # a preview says what --leave-bank-diff will do
        code, out, err = run_cli(argv + ["--leave-bank-diff", "--bank", "test-c=third"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.engine.banks["test-a"]["config"]["reflect_mission"], "edited in the admin UI")
        self.assertEqual(self.engine.banks["test-c"], {"config": {"reflect_mission": "third"}})  # created
        self.assertIn("left as they are", out)
        accepted = Install(self.runtime).accepted_bank_diff_file
        accepted.write_text("bank test-z: accepted after an upgrade\n")
        self.assertEqual(run_cli(argv + ["--leave-bank-diff"], self.runner)[0], 0)
        self.assertTrue(accepted.exists())  # differences were left: the accepted ones stay accepted
        for extra in (["--bank", "test-a=another mission"], ["--banks-file", str(self.runtime / "banks.json")]):
            code, out, err = run_cli(argv + ["--leave-bank-diff", *extra], self.runner)
            self.assertEqual(code, 2, extra)  # a change of banks is never left unapplied
            self.assertIn("settings only", err)
        settings = (self.runtime / "settings.env").read_bytes()
        code, out, err = run_cli(argv[:-1] + ["SYNEDARA_LAN_URL=http://other.synedara.test", "--leave-bank-diff",
                                              "--accept-bank-diff"], self.runner)
        self.assertEqual(code, 2)
        self.assertIn("not both", err)
        self.assertEqual((self.runtime / "settings.env").read_bytes(), settings)  # refused before any write

    def test_moving_a_bind_address_on_a_held_port_is_not_refused(self):
        self.assertEqual(self.install()[0], 0)
        before = Install(self.runtime).settings()
        lifecycle.preflight.run.reset_mock()
        with mock.patch.object(lifecycle.preflight, "port_free", return_value=False) as port_free:
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                      "SYNEDARA_CONSOLE_BIND=127.0.0.1", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 0, err)  # the same port, held by the install's own Console
        self.assertEqual(port_free.call_count, 0)
        self.assertEqual(lifecycle.preflight.run.call_count, 0)  # a port change alone needs no host preflight
        self.assertNotEqual(before["SYNEDARA_CONSOLE_BIND"], "127.0.0.1")

    def test_configure_checks_the_ports_it_does_not_hold(self):
        self.assertEqual(self.install()[0], 0)
        before = Install(self.runtime).settings()
        checked = []
        with mock.patch.object(lifecycle.preflight, "port_free", side_effect=lambda b, p: checked.append(p) or False):
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                      "SYNEDARA_CONSOLE_PORT=8799", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("Synedara Console port", err)
        self.assertEqual(checked, ["8799"])  # only the new one; the held ones are the install's own
        self.assertEqual(Install(self.runtime).settings()["SYNEDARA_CONSOLE_PORT"], before["SYNEDARA_CONSOLE_PORT"])

    def test_a_failing_step_names_itself_and_the_next_action(self):
        self.runner.on(lambda args: args[:2] == ["docker", "compose"] and "pull" in args,
                       result(1, stderr="pull access denied"))
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("install stopped at: pulling images", err)
        self.assertIn("pull access denied", err)
        self.assertIn("--reinstall", err)  # the next action
        self.assertNotIn("up", [a[0] for a in self.runner.compose_actions()])  # no later step ran

    def test_each_failing_step_gives_a_next_action_that_works(self):
        with mock.patch.object(lifecycle.preflight, "run", return_value=["LAN port 0.0.0.0:8750 is in use"]):
            code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("install stopped at: preflight", err)
        self.assertIn("Next: fix it, then run the same install again.", err)  # nothing saved: no --reinstall
        with mock.patch.object(lifecycle, "write_pass_through", side_effect=SynedaraError("cannot place the login")):
            code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("install stopped at: writing the install's files: cannot place the login", err)
        self.assertIn("Next: fix it, then run the same install again with --reinstall.", err)  # settings saved
        with mock.patch.object(lifecycle.schedule, "install", side_effect=SynedaraError("crontab refused")):
            code, out, err = self.install("--reinstall", "--schedule")
        self.assertEqual(code, 1)
        self.assertIn("install stopped at: the schedule: crontab refused", err)
        self.assertIn("Next: fix it, then run the same install again with --reinstall.", err)
        self.assertNotIn("installed_version", json.loads((self.runtime / "state.json").read_text()))
        self.assertEqual(self.console["start"].call_count, 0)  # no later step ran
        self.console["start"].side_effect = SynedaraError("port in use")
        code, out, err = self.install("--reinstall")
        self.assertEqual(code, 1)
        self.assertIn("the Synedara Console did not start: port in use", err)
        self.assertNotIn("install stopped at", err)  # its own next actions, not a second, conflicting one
        self.assertIn("installed_version", json.loads((self.runtime / "state.json").read_text()))  # it is installed

    def test_set_takes_only_known_synedara_settings(self):
        self.assertEqual(self.install()[0], 0)
        before = (self.runtime / "settings.env").read_bytes()
        for item, text in (("HINDSIGHT_API_LLM_MODEL=x", "not a Synedara setting"),
                           ("SYNEDARA_ENGNE_CPUS=2", "unknown setting SYNEDARA_ENGNE_CPUS"),
                           ("SYNEDARA_ENGINE_IMAGE_PIN=other", "a reviewed pin")):
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set", item], self.runner)
            self.assertEqual(code, 1, item)
            self.assertIn(text, err)
        self.assertEqual((self.runtime / "settings.env").read_bytes(), before)

    def test_a_new_cpu_count_reaches_the_embedding_model(self):
        self.assertEqual(self.install()[0], 0)
        self.runner.calls.clear()
        self.assertEqual(run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                  "SYNEDARA_EMBEDDINGS_CPUS=1", "--leave-bank-diff"], self.runner)[0], 0)
        init = [c for c in self.runner.commands("docker", "exec") if "/opt/synedara-embeddings/init.sh" in c]
        self.assertEqual(len(init), 1)
        self.assertIn("SYNEDARA_EMBEDDINGS_CPUS=1", init[0])  # num_thread follows
        self.runner.calls.clear()
        self.assertEqual(run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                  "SYNEDARA_ENGINE_CPUS=2", "--leave-bank-diff"], self.runner)[0], 0)
        self.assertEqual([c for c in self.runner.commands("docker", "exec") if "init.sh" in " ".join(c)], [])

    def test_a_console_restart_that_did_not_happen_is_owed(self):
        self.assertEqual(self.install()[0], 0)
        with mock.patch("synedara_console.service.running_pid", return_value=4242), \
                mock.patch("synedara_console.service.stop") as stop, \
                mock.patch("synedara_console.service.start") as start:
            with mock.patch.object(lifecycle.bankfile, "apply", side_effect=lifecycle.SynedaraError("later step")):
                self.assertEqual(run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                          "SYNEDARA_CONSOLE_PORT=8799", "--leave-bank-diff"], self.runner)[0], 1)
            self.assertEqual(start.call_count, 0)
            self.assertEqual(run_cli(["--runtime-dir", str(self.runtime), "configure", "--leave-bank-diff"],
                                     self.runner)[0], 0)
            self.assertEqual((stop.call_count, start.call_count), (1, 1))  # owed, done by the next run

    def test_a_console_that_does_not_come_back_gets_its_old_settings(self):
        self.assertEqual(self.install()[0], 0)
        before = read_env(self.runtime / "settings.env")
        with mock.patch("synedara_console.service.running_pid", return_value=4242), \
                mock.patch("synedara_console.service.stop"), \
                mock.patch("synedara_console.service.start",
                           side_effect=[lifecycle.SynedaraError("port refused"), 4243]) as start:
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                      "SYNEDARA_CONSOLE_PORT=8799", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("previous Console settings", err)
        self.assertEqual(start.call_count, 2)  # tried with the new settings, then again with the old ones
        self.assertEqual(read_env(self.runtime / "settings.env").get("SYNEDARA_CONSOLE_PORT"),
                         before.get("SYNEDARA_CONSOLE_PORT"))
        self.assertEqual(read_env(self.runtime / "settings.env"), before)  # no default copied back with them

    def test_a_console_that_starts_on_neither_settings_is_reported_down(self):
        self.assertEqual(self.install()[0], 0)
        with mock.patch("synedara_console.service.running_pid", return_value=4242), \
                mock.patch("synedara_console.service.stop"), \
                mock.patch("synedara_console.service.start", side_effect=lifecycle.SynedaraError("port refused")):
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                      "SYNEDARA_CONSOLE_PORT=8799", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("it is not running", err)
        self.assertIn("synedara console start", err)
        self.assertTrue(Install(self.runtime).state()["pending"]["console_restart"])  # still owed
        self.assertNotIn("SYNEDARA_CONSOLE_PORT", read_env(self.runtime / "settings.env"))  # the previous: saved

    def test_the_console_restarts_on_its_new_settings(self):
        self.assertEqual(self.install()[0], 0)
        with mock.patch("synedara_console.service.running_pid", return_value=4242), \
                mock.patch("synedara_console.service.stop") as stop, \
                mock.patch("synedara_console.service.start") as start:
            self.assertEqual(run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                      "SYNEDARA_LAN_URL=http://memory.synedara.test", "--leave-bank-diff"],
                                     self.runner)[0], 0)
            self.assertEqual((stop.call_count, start.call_count), (0, 0))  # not its settings
            self.assertEqual(run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                      "SYNEDARA_CONSOLE_PORT=8799", "--leave-bank-diff"], self.runner)[0], 0)
            self.assertEqual((stop.call_count, start.call_count), (1, 1))

    def test_configure_never_switches_the_engine_image(self):
        self.assertEqual(self.install()[0], 0)
        running = json.loads((self.runtime / "state.json").read_text())["engine_image"]
        self.runner.on(starts("docker", "inspect"), healthy_inspect(image=running))
        self.runner.calls.clear()
        new = "ghcr.io/vectorize-io/hindsight:1.1.0@sha256:" + "5" * 64
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                  f"SYNEDARA_ENGINE_IMAGE_OVERRIDE={new}"], self.runner)
        self.assertEqual(code, 0, err)
        up = next(c for c in self.runner.calls if c.args[:2] == ["docker", "compose"] and "up" in c.args)
        self.assertEqual(up.kwargs["env"]["SYNEDARA_ENGINE_IMAGE_OVERRIDE"], running)
        self.assertIn("Run `synedara upgrade`", out)
        self.assertEqual(read_env(self.runtime / "settings.env")["SYNEDARA_ENGINE_IMAGE_OVERRIDE"], new)
        # `up` with the engine stopped keeps the recorded image too
        answers = iter([result(1)])  # stopped at first, then healthy once started

        self.runner.on(starts("docker", "inspect", "synedara-engine"),
                       lambda args, kw: next(answers, healthy_inspect(image=running)))
        self.runner.calls.clear()
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "up"], self.runner)
        self.assertEqual(code, 0, err)
        up = next(c for c in self.runner.calls if c.args[:2] == ["docker", "compose"] and "up" in c.args)
        self.assertEqual(up.kwargs["env"]["SYNEDARA_ENGINE_IMAGE_OVERRIDE"], running)

    def test_configure_refuses_alias_collision(self):
        self.assertEqual(self.install()[0], 0)
        self.engine.banks["test-a"]["extra"] = {"matched_aliases": ["test-z"]}
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--bank", "test-z="],
                                 self.runner)
        self.assertEqual(code, 1)
        self.assertIn("already aliases", err)
        self.assertNotIn("test-z", self.engine.banks)

    def test_extra_lan_ports(self):
        self.assertEqual(self.install("--set", "SYNEDARA_EXTRA_LAN_PORTS=18890,127.0.0.1:18891")[0], 0)
        rendered = (self.runtime / "rendered" / "compose.ports.yaml").read_text()
        self.assertIn('"0.0.0.0:18890:8080"', rendered)
        self.assertIn('"127.0.0.1:18891:8080"', rendered)
        from synedara_cli.settings import Install
        from synedara_cli.stack import Stack
        install = Install(self.runtime)
        ports = {(p["host_ip"], p["published"]) for p in
                 Stack(install, self.runner).config(install.settings())["services"]["gateway"]["ports"]}
        self.assertIn(("127.0.0.1", "18891"), ports)
        self.assertIn(("0.0.0.0", "18890"), ports)
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                  "SYNEDARA_EXTRA_LAN_PORTS="], self.runner)
        self.assertEqual(code, 0, err)
        self.assertFalse((self.runtime / "rendered" / "compose.ports.yaml").exists())

    def test_bad_extra_port_refused(self):
        for value in ("http", "8751"):  # not a port; the public listener's port
            code, out, err = self.install("--set", f"SYNEDARA_EXTRA_LAN_PORTS={value}")
            self.assertEqual(code, 1)
            self.assertIn("SYNEDARA_EXTRA_LAN_PORTS", err)
            self.assertFalse((self.runtime / "secrets.env").exists())

    def test_engine_and_llm_settings_pass_through(self):
        self.assertEqual(self.install("--engine-setting", "HINDSIGHT_API_LLM_OUTPUT_LANGUAGE=English")[0], 0)
        self.assertEqual(read_env(self.runtime / "engine.env"), {"HINDSIGHT_API_LLM_OUTPUT_LANGUAGE": "English"})
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--engine-setting", "PATH=/x"],
                                 self.runner)
        self.assertEqual(code, 1)
        self.assertIn("not an engine setting", err)

    def test_status(self):
        self.assertEqual(self.install()[0], 0)
        self.runner.on(has("ps", "--format"), result(stdout=json.dumps(
            {"Name": "synedara-engine", "State": "running", "Health": "healthy"}) + "\n"))
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "status"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertIn("synedara-engine", out)
        self.assertIn("banks: test-a, test-b", out)

    def test_uninstall_keeps_data_and_purge_needs_confirmation(self):
        self.assertEqual(self.install()[0], 0)
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "uninstall"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("needs confirmation", err)
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "uninstall", "--yes", "--purge"], self.runner)
        self.assertEqual(code, 1)
        self.assertTrue(self.runtime.exists())
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "uninstall", "--yes"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertIn(["down", "--remove-orphans"], self.runner.compose_actions())
        self.assertTrue((self.runtime / "secrets.env").exists())
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "uninstall", "--yes", "--purge", "--i-know"],
                                 self.runner)
        self.assertEqual(code, 0, err)
        self.assertIn(["down", "--remove-orphans", "--volumes"], self.runner.compose_actions())
        self.assertFalse(self.runtime.exists())


class NoBanksTest(InstallHarness):
    """A completed install whose settings.env lost SYNEDARA_BANKS (edited by hand): Compose is never run."""

    def setUp(self):
        super().setUp()
        self.assertEqual(self.install()[0], 0)
        settings = read_env(self.runtime / "settings.env")
        self.assertIn("SYNEDARA_BANKS", settings)
        del settings["SYNEDARA_BANKS"]
        write_env(self.runtime / "settings.env", settings)
        self.compose_before = len(self.runner.commands("docker", "compose"))

    def test_a_stack_command_names_the_settings_file(self):
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "up"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn(f"no banks are set in {self.runtime / 'settings.env'}", err)
        self.assertNotIn("setup is not finished", err)
        self.assertEqual(len(self.runner.commands("docker", "compose")), self.compose_before)

    def test_uninstall_stops_before_removing_anything(self):
        crontab_writes = len(self.runner.commands("crontab", "-"))
        with mock.patch("synedara_console.service.stop") as stop:
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "uninstall", "--yes"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("no banks are set", err)
        self.assertEqual(stop.call_count, 0)
        self.assertEqual(len(self.runner.commands("crontab", "-")), crontab_writes)
        self.assertEqual(len(self.runner.commands("docker", "compose")), self.compose_before)


class OwnSettingsTest(InstallHarness):
    """settings.env holds only what was set for the install, so the checkout's pins and defaults stay in effect."""

    def own(self):
        return read_env(self.runtime / "settings.env")

    def cli(self, *argv):
        return run_cli(["--runtime-dir", str(self.runtime), *argv], self.runner)

    def engine_image(self):
        install = Install(self.runtime)
        return Stack(install, self.runner).config(install.settings())["services"]["engine"]["image"]

    def test_an_install_and_configure_write_only_what_was_set(self):
        code, out, err = self.install("--set", "SYNEDARA_AI=off")  # given, though equal to its default: kept
        self.assertEqual(code, 0, err)
        self.assertEqual(self.own(), {"SYNEDARA_LAN_PORT": str(self.engine.port), "SYNEDARA_AI": "off",
                                      "SYNEDARA_BANKS": "test-a,test-b"})
        code, out, err = self.cli("configure", "--set", "SYNEDARA_LAN_URL=http://memory.synedara.test",
                                  "--leave-bank-diff")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.own(), {"SYNEDARA_LAN_PORT": str(self.engine.port), "SYNEDARA_AI": "off",
                                      "SYNEDARA_BANKS": "test-a,test-b",
                                      "SYNEDARA_LAN_URL": "http://memory.synedara.test"})
        self.assertEqual(list(self.own()), sorted(self.own()))  # one order: a run that changes nothing changes no byte

    def test_a_new_pin_in_the_checkout_reaches_check_and_upgrade(self):
        self.assertEqual(self.install()[0], 0)
        old = self.pins["SYNEDARA_ENGINE_IMAGE_PIN"]
        new = "ghcr.io/vectorize-io/hindsight:1.1.1@sha256:" + "6" * 64
        self.pins.update(SYNEDARA_ENGINE_IMAGE_PIN=new, SYNEDARA_EMBEDDINGS_MODEL_DIGEST="sha256:" + "cd" * 32)
        self.runner.on(starts("docker", "inspect"), healthy_inspect(image=old))
        self.runner.on(starts("docker", "pull"), result(1, stderr="pull stopped here"))
        code, out, err = self.cli("upgrade")
        self.assertIn(["docker", "pull", new], self.runner.commands("docker", "pull"), out + err)
        self.runner.on(contains("--modelfile"), result(stdout=f"FROM /root/.ollama/models/blobs/sha256-{'ab' * 32}\n"))
        code, out, err = self.cli("check")
        self.assertIn(f"differ from the pin sha256:{'cd' * 32}", out + err)

    def older_install(self, **frozen_pins):
        """settings.env as an earlier version wrote it: every pin and default copied, with the pins given."""
        self.assertEqual(self.install()[0], 0)
        frozen = {**self.pins, **read_env(Path(lifecycle.REPO, "stack/defaults.env")), **self.own(),
                  "SYNEDARA_ENGINE_CPUS": "2", **frozen_pins}
        write_env(self.runtime / "settings.env", frozen)
        state = json.loads((self.runtime / "state.json").read_text())
        state.pop("settings_own_only", None)
        (self.runtime / "state.json").write_text(json.dumps(state))
        return frozen

    def test_an_older_install_reads_the_checkouts_pins_before_and_after_its_migration(self):
        older = "ghcr.io/vectorize-io/hindsight:1.0.0@sha256:" + "7" * 64
        frozen = self.older_install(SYNEDARA_ENGINE_IMAGE_PIN=older, SYNEDARA_EMBEDDINGS_MODEL_DIGEST="UNRESOLVED")
        self.runner.on(contains("--modelfile"), result(stdout=f"FROM /root/.ollama/models/blobs/sha256-{'ab' * 32}\n"))
        code, out, err = self.cli("check")  # reads only: the copies stay, but the checkout's pins are used
        self.assertIn("embedding model weights match the pin", out + err)
        self.assertEqual(self.own(), frozen)
        self.runner.on(starts("docker", "inspect"), healthy_inspect(image=older))
        self.runner.on(starts("docker", "pull"), result(1, stderr="pull stopped here"))
        self.cli("upgrade")
        pulled = self.runner.commands("docker", "pull")
        self.assertIn(["docker", "pull", self.pins["SYNEDARA_ENGINE_IMAGE_PIN"]], pulled)
        self.assertEqual(self.own(), {"SYNEDARA_LAN_PORT": str(self.engine.port), "SYNEDARA_BANKS": "test-a,test-b",
                                      "SYNEDARA_ENGINE_CPUS": "2"})  # migrated before the upgrade ran

    def test_an_older_install_with_nothing_copied_is_only_marked(self):
        self.assertEqual(self.install()[0], 0)
        state = json.loads((self.runtime / "state.json").read_text())
        state.pop("settings_own_only")
        (self.runtime / "state.json").write_text(json.dumps(state))
        write_env(self.runtime / "settings.env", self.own(),  # as an earlier version wrote a bare install's
                  header="Synedara settings (written by `synedara`; edit with `synedara configure`).")
        before = (self.runtime / "settings.env").read_bytes()
        self.assertEqual(self.cli("down")[0], 0)
        self.assertEqual((self.runtime / "settings.env").read_bytes(), before)
        log = (self.runtime / "console" / "changes.jsonl").read_text().splitlines()
        self.assertFalse(any("settings.env" in c for c in json.loads(log[-1])["changed"]), log[-1])
        self.assertTrue(Install(self.runtime).state()["settings_own_only"])

    def test_an_older_install_loses_its_frozen_copies_once(self):
        older = "ghcr.io/vectorize-io/hindsight:1.0.0@sha256:" + "7" * 64
        frozen = self.older_install(SYNEDARA_ENGINE_IMAGE_PIN=older)
        self.assertEqual(self.engine_image(), self.pins["SYNEDARA_ENGINE_IMAGE_PIN"])  # compose skips the copy too
        self.cli("status")
        self.assertEqual(self.own(), frozen)  # a reading command writes nothing
        code, out, err = self.cli("configure", "--leave-bank-diff")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.own(), {"SYNEDARA_LAN_PORT": str(self.engine.port), "SYNEDARA_BANKS": "test-a,test-b",
                                      "SYNEDARA_ENGINE_CPUS": "2"})
        self.assertEqual(self.engine_image(), self.pins["SYNEDARA_ENGINE_IMAGE_PIN"])
        log = (self.runtime / "console" / "changes.jsonl").read_text().splitlines()
        self.assertTrue(any("copied at install time" in c for c in json.loads(log[-1])["changed"]), log[-1])
        # once: a default given explicitly afterwards stays
        self.assertEqual(self.cli("configure", "--set", "SYNEDARA_AI=off", "--leave-bank-diff")[0], 0)
        self.assertEqual(self.cli("configure", "--leave-bank-diff")[0], 0)
        self.assertEqual(self.own().get("SYNEDARA_AI"), "off")


class OnlineInstallTest(InstallTest):
    """The same flow at access=online: rendered agentgateway config and token, realm step."""
    ONLINE = True

    def setUp(self):
        super().setUp()
        self.steps = []
        # created by the first run only, as in Keycloak; later runs reuse it
        patcher = mock.patch("synedara_cli.realm.ensure_realm",
                             side_effect=lambda *a, **k: (self.steps.append("realm"), self.steps.count("realm") == 1)[1])
        self.realm = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("synedara_cli.lifecycle.check_mcp_edge",
                             side_effect=lambda *a, **k: self.steps.append("edge checked"))
        self.edge = patcher.start()
        self.addCleanup(patcher.stop)
        self.runner.on(lambda args: args[-2:] == ["restart", "mcp"],
                       lambda args, kwargs: (self.steps.append("mcp restarted"), result())[1])

    def test_the_mcp_edge_is_restarted_after_a_new_realm_and_checked(self):
        self.assertEqual(self.install()[0], 0)
        self.assertEqual(self.steps, ["realm", "mcp restarted", "edge checked"])
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.steps[3:], ["realm", "edge checked"])  # the realm exists: no restart, still checked

    def test_a_trailing_slash_is_saved_once_without_it(self):
        code, out, err = self.install("--set", "SYNEDARA_MCP_URL=https://mcp.synedara.test/",
                                      "--set", "SYNEDARA_AUTH_URL=https://auth.synedara.test/")
        self.assertEqual(code, 0, err)
        own = read_env(self.runtime / "settings.env")
        self.assertEqual((own["SYNEDARA_MCP_URL"], own["SYNEDARA_AUTH_URL"]),
                         ("https://mcp.synedara.test", "https://auth.synedara.test"))
        config = (self.runtime / "rendered" / "agentgateway.yaml").read_text()
        self.assertNotIn("synedara.test//", config)
        self.assertIn("https://auth.synedara.test/realms/", config)

    def install(self, *extra, pins_digest=WEIGHTS):
        return super().install(
            "--set", "SYNEDARA_ACCESS=online", "--set", "SYNEDARA_MCP_HOSTNAME=mcp.synedara.test",
            "--set", "SYNEDARA_AUTH_HOSTNAME=auth.synedara.test", "--set", "SYNEDARA_MCP_URL=https://mcp.synedara.test",
            "--set", "SYNEDARA_AUTH_URL=https://auth.synedara.test",
            "--set", "SYNEDARA_AUTH_ADMIN_URL=http://localhost:8752", "--set", "SYNEDARA_MCP_DEFAULT_BANK=test-a",
            *extra, pins_digest=pins_digest)

    def test_a_failed_mcp_restart_is_done_by_the_next_run(self):
        self.assertEqual(self.install()[0], 0)
        self.runner.on(lambda args: "restart" in args, result(1, stderr="restart failed"))
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                  "SYNEDARA_MCP_DEFAULT_BANK=test-b", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 1)
        self.runner.rules.pop(0)
        self.runner.calls.clear()
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertIn(["restart", "mcp"], [a[:2] for a in self.runner.compose_actions()])  # still owed
        self.runner.calls.clear()
        self.assertEqual(run_cli(["--runtime-dir", str(self.runtime), "configure", "--leave-bank-diff"],
                                 self.runner)[0], 0)
        self.assertNotIn(["restart", "mcp"], [a[:2] for a in self.runner.compose_actions()])  # done
        # restarted, then a later step (after the realm) fails: the next run owes no restart
        with mock.patch.object(lifecycle.bankfile, "apply", side_effect=lifecycle.SynedaraError("bank step failed")):
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                      "SYNEDARA_MCP_DEFAULT_BANK=test-a", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 1)
        self.runner.calls.clear()
        self.assertEqual(run_cli(["--runtime-dir", str(self.runtime), "configure", "--leave-bank-diff"],
                                 self.runner)[0], 0)
        self.assertNotIn(["restart", "mcp"], [a[:2] for a in self.runner.compose_actions()])

    def test_a_new_default_bank_reaches_the_mcp_edge(self):
        self.assertEqual(self.install()[0], 0)
        self.runner.calls.clear()
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                  "SYNEDARA_MCP_DEFAULT_BANK=test-b", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertIn("X-Bank-Id: test-b", (self.runtime / "rendered" / "agentgateway.yaml").read_text())
        self.assertIn(["restart", "mcp"], [a[:2] for a in self.runner.compose_actions()])  # the new file is mounted
        self.runner.calls.clear()
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--set",
                                  "SYNEDARA_LAN_URL=http://memory.synedara.test", "--leave-bank-diff"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertNotIn(["restart", "mcp"], [a[:2] for a in self.runner.compose_actions()])  # nothing to remount

    def test_install_end_to_end(self):
        super().test_install_end_to_end()
        self.assertEqual(self.realm.call_count, 1)
        rendered = self.runtime / "rendered"
        self.assertEqual(stat.S_IMODE(os.stat(rendered / "agentgateway.yaml").st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(rendered / "mcp-token").st_mode), 0o600)
        config = (rendered / "agentgateway.yaml").read_text()
        self.assertIn("issuer: https://auth.synedara.test/realms/synedara", config)
        self.assertIn("X-Bank-Id: test-a", config)
        secrets = read_env(self.runtime / "secrets.env")
        self.assertNotIn(secrets["SYNEDARA_MCP_TOKEN"], config)
        self.assertEqual((rendered / "mcp-token").read_text(), secrets["SYNEDARA_MCP_TOKEN"])
        self.assertIn("SYNEDARA_KC_ADMIN_PASSWORD", secrets)
        self.assertTrue(any("compose.online.yaml" in a for c in self.runner.commands("docker", "compose") for a in c))


if __name__ == "__main__":
    unittest.main()


class McpEdgeCheckTest(unittest.TestCase):
    """check_mcp_edge against a stand-in public listener on port 0."""

    def edge(self, status, challenge):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        hosts = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hosts.append((self.headers.get("Host"), self.path))
                self.send_response(status)
                if challenge:
                    self.send_header("WWW-Authenticate", challenge)
                self.send_header("Content-Length", "0")
                self.end_headers()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        settings = {"SYNEDARA_PUBLIC_BIND": "0.0.0.0", "SYNEDARA_PUBLIC_PORT": str(server.server_address[1]),
                    "SYNEDARA_MCP_HOSTNAME": "mcp.synedara.test"}
        return settings, hosts

    def test_a_token_challenge_with_metadata_passes(self):
        settings, hosts = self.edge(401, 'Bearer resource_metadata="https://mcp.synedara.test/.well-known/x"')
        with contextlib.redirect_stdout(io.StringIO()):
            lifecycle.check_mcp_edge(settings)
        self.assertEqual(hosts, [("mcp.synedara.test", "/mcp")])  # the public host name, as the proxy keeps it

    def test_anything_else_fails_with_what_was_seen(self):
        for status, challenge, seen in ((200, None, "HTTP 200"), (401, "Bearer", "HTTP 401, Bearer"),
                                        (502, None, "HTTP 502")):
            with self.subTest(status=status):
                settings, _ = self.edge(status, challenge)
                with self.assertRaises(SynedaraError) as e:
                    lifecycle.check_mcp_edge(settings, seconds=0)
                self.assertIn(seen, str(e.exception))
                self.assertIn("docker logs synedara-mcp", str(e.exception))
