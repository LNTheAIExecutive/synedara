"""check, guard, backup, restore, upgrade, schedule, snapshot wrapper, realm, preflight."""
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli import cron, main as cli, operations, preflight, realm, schedule
from synedara_cli.settings import PORT_KEYS, REPO, Install
from synedara_cli.stack import Stack
from synedara_cli.util import SynedaraError, read_env

from .support import (PLUGIN_VERSION, FakeRunner, StubEngine, contains, has, healthy_inspect, result, runtime_dir, starts,
                      write_settings)

BANKS = [{"id": "test-a", "mission": "m"}, {"id": "test-b", "mission": ""}]
PINNED_RELEASE = read_env(REPO / "stack" / "images.env")["SYNEDARA_ENGINE_RELEASE"]
PINNED_COMMIT = subprocess.run(["git", "-C", str(REPO / "hindsight"), "rev-parse", "HEAD"], capture_output=True,
                               text=True).stdout.strip()
WEIGHTS = "sha256:" + "cd" * 32


def run_cli(argv, runner):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv, runner=runner)
    return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    access = "local"

    def setUp(self):
        self.engine = StubEngine()
        for bank in BANKS:
            self.engine.banks[bank["id"]] = {"mission": bank["mission"]}
        self.tmp = runtime_dir()
        self.runtime = Path(self.tmp.name)
        settings = {"SYNEDARA_LAN_PORT": str(self.engine.port), "SYNEDARA_BANKS": "test-a,test-b",
                    "SYNEDARA_ACCESS": self.access}
        if self.access == "online":
            settings.update({"SYNEDARA_MCP_HOSTNAME": "mcp.synedara.test", "SYNEDARA_AUTH_HOSTNAME": "auth.synedara.test",
                             "SYNEDARA_MCP_URL": "https://mcp.synedara.test", "SYNEDARA_AUTH_URL": "https://auth.synedara.test",
                             "SYNEDARA_AUTH_ADMIN_URL": "http://localhost:8752", "SYNEDARA_MCP_DEFAULT_BANK": "test-a"})
        write_settings(self.runtime, settings, BANKS)
        if self.access == "online":
            with open(self.runtime / "secrets.env", "a") as f:
                f.write("SYNEDARA_KC_ADMIN_USER=admin\nSYNEDARA_KC_ADMIN_PASSWORD=kc-secret-pw\n"
                        "SYNEDARA_MCP_OAUTH_USER_PASSWORD=user-secret-pw\n")
        (self.runtime / "rendered").mkdir()
        (self.runtime / "rendered" / "agentgateway.yaml").write_text("x")
        (self.runtime / "rendered" / "mcp-token").write_text("x")
        self.install = Install(self.runtime)

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def cli(self, *argv, runner):
        return run_cli(["--runtime-dir", str(self.runtime), *argv], runner)


# --- check -------------------------------------------------------------------------------

class CheckTest(Base):
    def healthy_runner(self, **overrides):
        stack = Stack(self.install, FakeRunner())
        config = stack.config(self.install.settings())["services"]
        hashes = stack.config_hashes(self.install.settings())
        commit, release = PINNED_COMMIT, PINNED_RELEASE
        labels = {"org.opencontainers.image.version": release.lstrip("v"), "org.opencontainers.image.revision": commit}

        def inspect(args, kwargs):
            name = args[2]
            service = next(s for s, c in config.items() if c["container_name"] == name)
            image = overrides.get("image", {}).get(name, config[service]["image"])
            lab = {"com.docker.compose.config-hash": overrides.get("hash", {}).get(name, hashes[service]),
                   **(labels if name == "synedara-engine" else {})}
            return healthy_inspect(image=image, labels=lab)

        def repo_digests(args, kwargs):
            digest = overrides.get("digests", ["repo@" + c["image"].split("@")[1] for c in config.values()])
            return result(stdout=json.dumps(digest))

        runner = FakeRunner([
            (starts("docker", "inspect"), inspect),
            (starts("docker", "image", "inspect"), repo_digests),
            (has("status", "--porcelain"), result(stdout=overrides.get("porcelain", ""))),
            (has("submodule", "status"), result(stdout=f" {commit} hindsight ({release})")),
            (has("fetch", "--quiet"), result(overrides.get("fetch_rc", 0))),
            (has("rev-list", "--count"), result(stdout=overrides.get("behind", "0"))),
            (has("describe", "--tags", "--exact-match"), result(stdout=overrides.get("tag", release))),
            (has("rev-parse", "HEAD"), result(stdout=commit)),
            (contains("--modelfile"), result(stdout=f"FROM /root/.ollama/models/blobs/sha256-{overrides.get('weights', 'cd' * 32)}\n")),
            (has("ls-remote", "--tags"), result(overrides.get("lsremote_rc", 0), stdout=overrides.get(
                "tags", f"a\trefs/tags/v0.10.3\nb\trefs/tags/{release}\nc\trefs/tags/v99.0.0\nd\trefs/tags/v99.0.0^{{}}\n"))),
        ])
        return runner

    def check(self, runner, digest=WEIGHTS):
        with mock.patch("synedara_cli.settings.Install.pins", autospec=True,
                        side_effect=lambda s: {**read_env(REPO / "stack" / "images.env"), "SYNEDARA_EMBEDDINGS_MODEL_DIGEST": digest}):
            return self.cli("check", runner=runner)

    def test_clean_install_passes_and_reports_newer_release(self):
        code, out, err = self.check(self.healthy_runner())
        self.assertEqual(code, 0, out + err)
        self.assertIn("newer upstream release available: v99.0.0", out)
        self.assertIn(f"submodule and engine image both name {PINNED_RELEASE}", out)
        self.assertNotIn("FAIL", out)

    def test_the_engine_pin_comment_names_the_labels_check_compares(self):
        text = (REPO / "stack" / "images.env").read_text()
        self.assertIn(f"org.opencontainers.image.version={PINNED_RELEASE.lstrip('v')}", text)
        self.assertIn(f"org.opencontainers.image.revision={PINNED_COMMIT}", text)

    def test_failures(self):
        cases = {
            "local edits": dict(porcelain=" M stack/compose.yaml\n"),
            "differs from the rendered compose": dict(hash={"synedara-engine": "other"}),
            "expected": dict(image={"synedara-gateway": "caddy:latest"}),
            "does not match the pinned digest": dict(digests=["repo@sha256:" + "0" * 64]),
            f"images.env names {PINNED_RELEASE}": dict(tag="v0.10.3"),
            "differ from the pin": dict(weights="ef" * 32),
        }
        for text, override in cases.items():
            with self.subTest(text):
                code, out, err = self.check(self.healthy_runner(**override))
                self.assertEqual(code, 1, out)
                self.assertIn(text, out)

    def test_an_open_llm_alert_fails_check(self):
        (self.runtime / "alerts.json").write_text(json.dumps({
            "last_run": "2026-11-26T10:00:00+00:00", "alerts": {"openai-codex/gpt-x": {
                "member": "openai-codex/gpt-x", "provider": "openai-codex", "model": "gpt-x", "role": "primary",
                "reason": "calls", "kind": "auth", "title": "the primary LLM fails; calls go to the failover members",
                "error": "refresh_token_invalidated", "fix": "renew the login", "since": "2026-11-26T09:58:00+00:00",
                "last_seen": "2026-11-26T09:59:00+00:00"}}}))
        code, out, err = self.check(self.healthy_runner())
        self.assertEqual(code, 1, out + err)
        self.assertIn("FAIL    LLM primary openai-codex/gpt-x", out)

    def test_shallow_submodule_fetches_the_pinned_tag(self):
        runner = self.healthy_runner()
        fetched = []

        def describe(args, kwargs):
            return result(0, stdout=PINNED_RELEASE) if fetched else result(128, stderr="No names found")

        runner.on(has("describe", "--tags", "--exact-match"), describe)
        runner.on(has("fetch", "--depth", "1", "origin", "tag", PINNED_RELEASE),
                  lambda a, k: fetched.append(1) or result(0))
        code, out, err = self.check(runner)
        self.assertEqual(code, 0, out)
        self.assertEqual(fetched, [1])
        self.assertIn(f"submodule and engine image both name {PINNED_RELEASE}", out)

    def test_shallow_submodule_offline_fails_with_a_hint(self):
        runner = self.healthy_runner()
        runner.on(has("describe", "--tags", "--exact-match"), result(128, stderr="No names found"))
        runner.on(has("fetch", "--depth", "1", "origin", "tag", PINNED_RELEASE), result(128))
        code, out, err = self.check(runner)
        self.assertEqual(code, 1)
        self.assertIn("carries no tag", out)

    def test_offline_is_unknown_not_a_failure(self):
        code, out, err = self.check(self.healthy_runner(fetch_rc=1, lsremote_rc=128))
        self.assertEqual(code, 0, out)
        self.assertIn("unknown (offline or no upstream)", out)
        self.assertIn("newer upstream release: unknown (offline)", out)

    def test_behind_is_information(self):
        code, out, err = self.check(self.healthy_runner(behind="3"))
        self.assertEqual(code, 0, out)
        self.assertIn("3 commit(s) behind", out)

    def test_override_skips_release_match(self):
        with open(self.runtime / "settings.env", "a") as f:
            f.write("SYNEDARA_ENGINE_IMAGE_OVERRIDE=registry.synedara.test/engine@sha256:" + "1" * 64 + "\n")
        code, out, err = self.check(self.healthy_runner(tag="v0.10.3"))
        self.assertIn("engine image override in use", out)
        self.assertNotIn("images.env names", out)

    def test_failed_operations_reported(self):
        self.engine.stats["test-a"] = {"failed_operations": 2, "pending_operations": 1}
        code, out, err = self.check(self.healthy_runner())
        self.assertIn("bank test-a: 2 failed, 1 pending operations", out)


# --- guard -------------------------------------------------------------------------------

class GuardTest(Base):
    def test_resets_only_pages_that_refresh_too_often(self):
        self.engine.pages["test-a"] = [
            {"id": "p1", "name": "after consolidation", "trigger": {"refresh_after_consolidation": True, "mode": "delta"}},
            {"id": "p2", "name": "hourly", "trigger": {"refresh_cron": "17 * * * *", "budget": "low"}},
            {"id": "p3", "name": "nightly", "trigger": {"refresh_cron": "0 2 * * *"}},
            {"id": "p4", "name": "manual", "trigger": {"refresh_after_consolidation": False, "refresh_cron": None}},
        ]
        code, out, err = self.cli("guard", runner=FakeRunner())
        self.assertEqual(code, 1)
        triggers = {p["id"]: p["trigger"] for p in self.engine.pages["test-a"]}
        p1, p2 = (operations.staggered_cron("0 3 * * *", 120, "test-a", page) for page in ("p1", "p2"))
        self.assertEqual(triggers["p1"], {"refresh_after_consolidation": False, "mode": "delta", "refresh_cron": p1})
        self.assertEqual(triggers["p2"], {"refresh_cron": p2, "budget": "low", "refresh_after_consolidation": False})
        self.assertEqual(triggers["p3"], {"refresh_cron": "0 2 * * *"})
        self.assertEqual(out.count("FINDING"), 2)

    def test_guard_keeps_its_last_result(self):
        self.engine.pages["test-a"] = [{"id": "p2", "name": "hourly", "trigger": {"refresh_cron": "17 * * * *"}}]
        code, out, err = self.cli("guard", runner=FakeRunner())
        record = json.loads((self.runtime / "last-guard.json").read_text())
        self.assertEqual((code, record["failed"]), (1, True))
        self.assertEqual([f["level"] for f in record["findings"]], ["FAIL"])
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime / "last-guard.json").st_mode), 0o600)
        self.engine.close()  # the engine is down: the run stops, and says so in its record
        code, out, err = self.cli("guard", runner=FakeRunner())
        record = json.loads((self.runtime / "last-guard.json").read_text())
        self.assertEqual((code, record["failed"]), (1, True))
        self.assertTrue(record["findings"][-1]["message"].startswith("guard stopped: "))
        self.assertIn("Connection refused", record["findings"][-1]["message"])

    def test_an_interrupted_guard_is_recorded(self):
        with mock.patch.object(operations, "guard", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                operations.cmd_guard(self.install, FakeRunner(), None)
        record = json.loads((self.runtime / "last-guard.json").read_text())
        self.assertEqual((record["failed"], record["findings"][-1]["message"]), (True, "guard stopped: interrupted"))

    def test_no_findings(self):
        code, out, err = self.cli("guard", runner=FakeRunner())
        self.assertEqual(code, 0, err)
        self.assertIn("OK no findings", out)

    def test_cron_classification(self):
        r = operations.refreshes_too_often
        self.assertFalse(r({"refresh_cron": "0 3 * * *"}))
        self.assertFalse(r({"refresh_cron": "0 3 * * 1"}))
        self.assertTrue(r({"refresh_cron": "*/30 * * * *"}))
        self.assertTrue(r({"refresh_cron": "0 */6 * * *"}))
        self.assertTrue(r({"refresh_cron": "0 3,15 * * *"}))
        self.assertTrue(r({"refresh_cron": "@hourly"}))
        self.assertFalse(r({}))


# --- backup / restore --------------------------------------------------------------------

class BackupTest(Base):
    access = "online"

    def runner(self):
        return FakeRunner([(starts("docker", "inspect"), healthy_inspect(image="engine@sha256:" + "2" * 64))])

    def test_logical_backup(self):
        runner = self.runner()
        code, out, err = self.cli("backup", runner=runner)
        self.assertEqual(code, 0, err)
        execs = runner.commands("docker", "exec")
        self.assertIn(["docker", "exec", "synedara-engine", "hindsight-admin", "backup", "/tmp/synedara-backup.zip"], execs)
        cps = runner.commands("docker", "cp")
        self.assertEqual(cps[0][2], "synedara-engine:/tmp/synedara-backup.zip")
        self.assertEqual(cps[1][2], "synedara-auth:/opt/keycloak/data")
        # Keycloak's data is copied at rest: stopped around the copy
        actions = runner.compose_actions()
        self.assertEqual(actions, [["stop", "auth"], ["start", "auth"]])
        backup_dir = Path(out.split("Backup written: ")[1].strip())
        manifest = json.loads((backup_dir / "manifest.json").read_text())
        self.assertEqual(stat.S_IMODE(os.stat(backup_dir / "manifest.json").st_mode), 0o600)
        self.assertEqual(manifest["parts"], ["engine.zip", "auth-data"])
        self.assertEqual(manifest["method"], "logical")

    def test_cold_backup(self):
        runner = self.runner()
        code, out, err = self.cli("backup", "--cold", runner=runner)
        self.assertEqual(code, 0, err)
        self.assertEqual(runner.compose_actions(), [["stop"], ["start"]])
        self.assertEqual([c[2] for c in runner.commands("docker", "cp")],
                         ["synedara-engine:/home/hindsight/.pg0", "synedara-auth:/opt/keycloak/data"])

    def make_source(self, *parts):
        source = Path(tempfile.mkdtemp(dir=self.runtime))
        for part in parts:
            if part.endswith(".zip"):
                (source / part).write_text("zip")
            else:
                (source / part).mkdir()
        return source

    def test_restore_needs_confirmation(self):
        source = self.make_source("engine.zip")
        runner = self.runner()
        code, out, err = self.cli("restore", str(source), runner=runner)
        self.assertEqual(code, 1)
        self.assertIn("needs confirmation", err)
        self.assertEqual(runner.commands("docker", "exec"), [])

    def test_restore_logical_takes_a_backup_first(self):
        source = self.make_source("engine.zip")
        runner = self.runner()
        code, out, err = self.cli("restore", str(source), "--yes", runner=runner)
        self.assertEqual(code, 0, err)
        execs = runner.commands("docker", "exec")
        backup_at = execs.index(["docker", "exec", "synedara-engine", "hindsight-admin", "backup", "/tmp/synedara-backup.zip"])
        restore_at = execs.index(["docker", "exec", "synedara-engine", "hindsight-admin", "restore",
                                  "/tmp/synedara-restore.zip", "--yes"])
        self.assertLess(backup_at, restore_at)
        self.assertIn("Current data saved first", out)

    def test_restore_data_from_elsewhere_replaces_volumes(self):
        source = self.make_source("engine-pg0", "auth-data")
        runner = self.runner()
        code, out, err = self.cli("restore", str(source), "--yes", runner=runner)
        self.assertEqual(code, 0, err)
        runs = runner.commands("docker", "run")
        self.assertEqual(len(runs), 2)
        self.assertIn("synedara_engine_data:/target", runs[0])
        self.assertIn("chown -R 1000:1000 /target", runs[0][-1])
        self.assertIn("synedara_auth_data:/target", runs[1])
        self.assertIn("chown -R 1000:0 /target", runs[1][-1])
        self.assertIn(["up", "-d"], runner.compose_actions())

    def test_restore_refuses_unknown_source(self):
        code, out, err = self.cli("restore", str(self.make_source()), "--yes", runner=self.runner())
        self.assertEqual(code, 1)
        self.assertIn("no engine.zip", err)


class LocalRestoreTest(Base):
    def test_keycloak_data_into_local_install_refused(self):
        source = Path(tempfile.mkdtemp(dir=self.runtime))
        (source / "auth-data").mkdir()
        code, out, err = self.cli("restore", str(source), "--yes", runner=FakeRunner())
        self.assertEqual(code, 1)
        self.assertIn("access=local", err)


# --- upgrade -----------------------------------------------------------------------------

class UpgradeTest(Base):
    OLD = "ghcr.io/vectorize-io/hindsight:0.10.3@sha256:" + "3" * 64

    def runner(self):
        def copy(args, kwargs):  # `docker cp` creates its destination
            if ":" in args[2]:
                Path(args[3]).mkdir(parents=True, exist_ok=True)
            return result(0)

        return FakeRunner([(starts("docker", "inspect"), healthy_inspect(image=self.OLD)),
                           (starts("docker", "cp"), copy)])

    def upgrade(self, compare, *extra):
        outputs = iter([result(0), result(0), compare])

        def fake_snapshot(install, runner, action, *paths, url=None):
            return next(outputs)

        with mock.patch.object(operations, "snapshot", side_effect=fake_snapshot):
            runner = self.runner()
            outcome = self.cli("upgrade", *extra, runner=runner)
        return outcome, runner

    def test_success(self):
        (code, out, err), runner = self.upgrade(result(0, stdout="IDENTICAL: ..."))
        self.assertEqual(code, 0, err)
        target = self.install.pins()["SYNEDARA_ENGINE_IMAGE_PIN"]
        self.assertIn(["docker", "pull", target], runner.commands("docker", "pull"))
        ups = [c for c in runner.calls if c.args[:2] == ["docker", "compose"] and "up" in c.args]
        self.assertEqual(ups[0].kwargs["env"]["SYNEDARA_ENGINE_IMAGE_OVERRIDE"], target)
        # cold backup of the stopped volumes before the new image starts
        self.assertEqual(runner.compose_actions()[0], ["stop"])
        self.assertIn(f"plugin {PLUGIN_VERSION}", out)
        self.assertEqual(self.install.state()["engine_image"], target)

    def test_the_last_upgrade_is_kept(self):
        shape = "test-a: config.retain_mode changed shape"
        (code, out, err), runner = self.upgrade(result(1, stdout=shape + "\n"))
        self.assertEqual(code, 1)  # not accepted: rolled back
        record = json.loads((self.runtime / "last-upgrade.json").read_text())
        self.assertEqual((record["outcome"], record["from"], record["shape"], record["counts"]),
                         ("rolled back", self.OLD, [shape], []))
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime / "last-upgrade.json").st_mode), 0o600)
        accept = self.runtime / "accept.txt"
        accept.write_text(shape + "\n")
        (code, out, err), runner = self.upgrade(result(1, stdout=shape + "\n"), "--accept-diff", str(accept))
        self.assertEqual(code, 0, err)
        record = json.loads((self.runtime / "last-upgrade.json").read_text())
        self.assertEqual((record["outcome"], record["shape"]), ("upgraded", [shape]))
        count = "test-a: counts.total_nodes 5 -> 4"
        self.upgrade(result(1, stdout=count + "\n"))
        record = json.loads((self.runtime / "last-upgrade.json").read_text())
        self.assertEqual((record["outcome"], record["counts"]), ("rolled back", [count]))

    def test_count_difference_rolls_back(self):
        (code, out, err), runner = self.upgrade(result(1, stdout="test-a: counts.total_nodes 5 -> 4\n"))
        self.assertEqual(code, 1)
        self.assertIn("rolled back", err)
        ups = [c for c in runner.calls if c.args[:2] == ["docker", "compose"] and "up" in c.args]
        self.assertEqual(ups[-1].kwargs["env"]["SYNEDARA_ENGINE_IMAGE_OVERRIDE"], self.OLD)
        self.assertEqual(len(runner.commands("docker", "run")), 1)  # engine volume restored
        self.assertEqual(self.install.state()["engine_image"], self.OLD)

    def test_shape_difference_needs_acceptance(self):
        diff = "test-a: settings.config differs\n"
        (code, out, err), runner = self.upgrade(result(1, stdout=diff))
        self.assertEqual(code, 1)
        self.assertIn("rolled back", err)
        accepted = self.runtime / "accept.txt"
        accepted.write_text(diff)
        (code, out, err), runner = self.upgrade(result(1, stdout=diff), "--accept-diff", str(accepted))
        self.assertEqual(code, 0, err)
        self.assertIn("accepted", out)

    def test_already_on_target(self):
        target = self.install.pins()["SYNEDARA_ENGINE_IMAGE_PIN"]
        runner = FakeRunner([(starts("docker", "inspect"), healthy_inspect(image=target))])
        code, out, err = self.cli("upgrade", runner=runner)
        self.assertEqual(code, 0)
        self.assertIn("Already on", out)
        self.assertEqual(runner.commands("docker", "pull"), [])


# --- schedule ----------------------------------------------------------------------------

class CronTest(unittest.TestCase):
    def at(self, text):
        from datetime import datetime
        return datetime.fromisoformat(text)

    def test_next_runs(self):
        cases = {("30 3 * * *", "2026-10-31T01:00"): ["2026-10-31T03:30", "2026-11-01T03:30"],
                 ("30 3 * * *", "2026-10-31T03:30"): ["2026-11-01T03:30", "2026-11-02T03:30"],  # strictly after
                 ("*/20 2 * * *", "2026-10-31T02:15"): ["2026-10-31T02:20", "2026-10-31T02:40"],
                 ("0 9 * * mon-fri", "2026-10-30T10:00"): ["2026-11-02T09:00", "2026-11-03T09:00"],  # Fri, then Mon
                 ("0 0 13 * 5", "2026-11-01T00:00"): ["2026-11-06T00:00", "2026-11-13T00:00"],  # a Friday or the 13th
                 ("0 0 1 jan,jul *", "2026-10-31T00:00"): ["2027-01-01T00:00", "2027-07-01T00:00"],
                 # `*/2` starts with `*`: unrestricted for vixie cron, so odd days AND Mondays, not OR
                 ("0 0 */2 * 1", "2026-11-01T00:00"): ["2026-11-09T00:00", "2026-11-23T00:00"],
                 ("15 4 * * 0", "2026-10-31T00:00"): ["2026-11-01T04:15", "2026-11-08T04:15"],
                 ("15 4 * * 7", "2026-10-31T00:00"): ["2026-11-01T04:15", "2026-11-08T04:15"]}  # 7 is Sunday too
        for (expr, after), expected in cases.items():
            with self.subTest(expr=expr, after=after):
                got = [t.isoformat(timespec="minutes") for t in cron.next_runs(expr, self.at(after), 2)]
                self.assertEqual(got, expected)

    def test_refusals(self):
        for expr in ("61 3 * * *", "0 24 * * *", "0 3 32 * *", "0 3 * 13 *", "0 3 * * 8", "*/0 * * * *",
                     "0 3 * * funday", "0 3 * *", "5-1 * * * *", "0 3 * * * *", "@reboot", "@often", "1,,2 * * * *",
                     "² 3 * * *", "٣ 3 * * *", "*/٢ * * * *",  # digits only as cron reads them (ASCII)
                     "0 3 31 2 *", "0 0 30 feb *"):  # never runs
            with self.subTest(expr):
                with self.assertRaises(SynedaraError):
                    cron.parse(expr)

    def test_macros_as_cron_reads_them(self):
        for macro, expr in (("@daily", "0 0 * * *"), ("@midnight", "0 0 * * *"), ("@hourly", "0 * * * *"),
                            ("@weekly", "0 0 * * 0"), ("@monthly", "0 0 1 * *"), ("@yearly", "0 0 1 1 *"),
                            ("@annually", "0 0 1 1 *")):
            after = self.at("2026-10-31T01:30")
            self.assertEqual(cron.next_runs(macro, after, 3), cron.next_runs(expr, after, 3), macro)

    def test_a_time_the_spring_clock_change_skips(self):
        import os
        import time
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()
        try:
            runs = cron.next_runs("30 2 * * *", self.at("2027-03-27T12:00"), 2)
            self.assertEqual([cron.skipped(t) for t in runs], [True, False])  # 2027-03-28 02:30 does not exist there
        finally:
            if old is None:
                os.environ.pop("TZ")
            else:
                os.environ["TZ"] = old
            time.tzset()

    def test_the_schedule_times_are_validated(self):
        from synedara_cli.settings import validate
        settings = {**Install(tempfile.mkdtemp()).pins(), **Install(tempfile.mkdtemp()).defaults()}
        validate(settings, [{"id": "test-a"}])
        for key in ("SYNEDARA_SCHEDULE_GUARD", "SYNEDARA_SCHEDULE_CHECK", "SYNEDARA_SCHEDULE_WATCH"):
            with self.assertRaisesRegex(SynedaraError, key):
                validate({**settings, key: "99 3 * * *"}, [{"id": "test-a"}])


class ScheduleTest(Base):
    def test_foreign_lines_are_kept(self):
        foreign = "0 1 * * * /usr/bin/something\n# a comment"
        runner = FakeRunner([(starts("crontab", "-l"), result(stdout=foreign))])
        schedule.install(self.install, runner, self.install.settings())
        written = runner.calls[-1].kwargs["input_text"]
        self.assertTrue(written.startswith(foreign))
        self.assertEqual(written.count(schedule.marker(self.install)), 3)  # guard, check, LLM watch
        # installing again replaces, not duplicates
        runner2 = FakeRunner([(starts("crontab", "-l"), result(stdout=written))])
        schedule.install(self.install, runner2, self.install.settings())
        self.assertEqual(runner2.calls[-1].kwargs["input_text"].count(schedule.marker(self.install)), 3)
        runner3 = FakeRunner([(starts("crontab", "-l"), result(stdout=written))])
        schedule.remove(self.install, runner3)
        self.assertEqual(runner3.calls[-1].kwargs["input_text"].strip(), foreign)

    def test_bad_cron_refused(self):
        settings = {**self.install.settings(), "SYNEDARA_SCHEDULE_GUARD": "daily"}
        with self.assertRaises(SynedaraError):
            schedule.lines(self.install, settings)


# --- snapshot wrapper --------------------------------------------------------------------

class SnapshotWrapperTest(Base):
    def test_a_snapshot_is_private(self):
        out = self.runtime / "snap.json"

        def take(args, kwargs):
            Path(args[-1]).write_text("{}")
            os.chmod(args[-1], 0o644)  # as ops/snapshot.py leaves it, with a usual umask
            return result(0)
        operations.snapshot(self.install, FakeRunner([(lambda a: "take" in a, take)]), "take", out)
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)

    def test_maps_install_to_snapshot_inputs(self):
        runner = FakeRunner()
        captured = {}

        def take(args, kwargs):
            secrets_file = kwargs["env"]["HINDSIGHT_SECRETS_FILE"]
            captured["secrets"] = Path(secrets_file).read_text()
            captured["mode"] = oct(Path(secrets_file).stat().st_mode & 0o777)
            captured["url"] = kwargs["env"]["HINDSIGHT_API_URL"]
            return result(0, stdout="written\n")

        runner.on(contains("snapshot.py"), take)
        code, out, err = self.cli("snapshot", "take", str(self.runtime / "s.json"), runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual(captured["secrets"], "HINDSIGHT_API_TENANT_API_KEY=test-tenant-key\n")
        self.assertEqual(captured["mode"], "0o600")
        self.assertEqual(captured["url"], f"http://127.0.0.1:{self.engine.port}")
        self.assertFalse(any(Path("/tmp").glob("synedara-snapshot-*")), "temporary key file left behind")


# --- realm -------------------------------------------------------------------------------

class RealmTest(Base):
    access = "online"

    def test_fresh_realm(self):
        state = {"realm": False, "scope": False}

        def kcadm(args, kwargs):
            script = args[-1]
            self.assertNotIn("kc-secret-pw", " ".join(args))  # admin password only in env
            if "get realms/synedara" in script:
                return result(0 if state["realm"] else 1)
            if "create realms" in script:
                state["realm"] = True
            if "get client-scopes" in script:
                return result(stdout=json.dumps([{"id": "s1", "name": realm.SCOPE}] if state["scope"] else []))
            if "create client-scopes " in script and "protocol-mappers" not in script:
                state["scope"] = True
            if "default-default-client-scopes" in script and " get " in f" {script} ":
                return result(stdout="[]")
            if "get users" in script:
                return result(stdout="[]")
            if "get components" in script:
                return result(stdout=json.dumps([{"id": "c1", "providerId": "trusted-hosts", "subType": "anonymous",
                                                  "config": {"trusted-hosts": []}}]))
            return result(0)

        runner = FakeRunner([(starts("docker", "exec"), kcadm)])
        settings = {**self.install.settings(), "SYNEDARA_DCR_TRUSTED_HOSTS": "assistant.synedara.test"}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            created = realm.ensure_realm(Stack(self.install, runner), settings, self.install.secrets())
        self.assertIs(created, True)
        scripts = [c.args[-1] for c in runner.calls]
        self.assertTrue(any("create realms -s realm=synedara" in s for s in scripts))
        mapper = next(s for s in scripts if "protocol-mappers" in s)
        self.assertIn("https://mcp.synedara.test/mcp", mapper)
        self.assertTrue(any("update realms/synedara/default-default-client-scopes/s1" in s for s in scripts))
        self.assertTrue(any('--new-password "$KC_USER_PASSWORD"' in s for s in scripts))
        update = next(s for s in scripts if "update components/c1" in s)
        self.assertIn("assistant.synedara.test", update)
        create = next(s for s in scripts if "create users" in s)
        for part in ("-s email=synedara-mcp@auth.synedara.test", "-s firstName=Synedara", "-s lastName=MCP",
                     "-s emailVerified=true"):
            self.assertIn(part, create)  # the realm's user profile requires them; else a profile form at sign-in
        first = runner.calls[0]
        self.assertIn("KC_ADMIN_PASSWORD", first.args)  # named on the command line ...
        self.assertEqual(first.kwargs["env"]["KC_ADMIN_PASSWORD"], "kc-secret-pw")  # ... valued in the env

    def test_existing_realm_reused(self):
        def kcadm(args, kwargs):
            script = args[-1]
            if "get client-scopes" in script:
                return result(stdout=json.dumps([{"id": "s1", "name": realm.SCOPE}]))
            if "default-default-client-scopes" in script:
                return result(stdout=json.dumps([{"id": "s1"}]))
            if "get users" in script:
                return result(stdout=json.dumps([{"id": "u1", "username": realm.MCP_USER,
                                                  "email": "synedara-mcp@auth.synedara.test", "firstName": "Synedara",
                                                  "lastName": "MCP", "emailVerified": True}]))
            return result(0)

        runner = FakeRunner([(starts("docker", "exec"), kcadm)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            created = realm.ensure_realm(Stack(self.install, runner), self.install.settings(), self.install.secrets())
        self.assertIs(created, False)
        scripts = [c.args[-1] for c in runner.calls]
        self.assertFalse(any("create " in s for s in scripts), scripts)
        self.assertIn("exists, reused", out.getvalue())
        self.assertIn("no trusted hosts set", out.getvalue())


    def test_an_existing_user_without_a_profile_gets_one_and_nothing_else(self):
        def kcadm(args, kwargs):
            script = args[-1]
            if "get client-scopes" in script:
                return result(stdout=json.dumps([{"id": "s1", "name": realm.SCOPE}]))
            if "default-default-client-scopes" in script:
                return result(stdout=json.dumps([{"id": "s1"}]))
            if "get users" in script:  # restored Keycloak data, a user made before profiles were required
                return result(stdout=json.dumps([{"id": "u1", "username": realm.MCP_USER, "firstName": "Kept"}]))
            return result(0)

        runner = FakeRunner([(starts("docker", "exec"), kcadm)])
        with contextlib.redirect_stdout(io.StringIO()):
            realm.ensure_realm(Stack(self.install, runner), self.install.settings(), self.install.secrets())
        scripts = [c.args[-1] for c in runner.calls]
        updates = [s for s in scripts if "update users/u1" in s]
        self.assertEqual(len(updates), 1, scripts)
        self.assertIn("-s email=synedara-mcp@auth.synedara.test", updates[0])
        self.assertIn("-s emailVerified=true", updates[0])
        self.assertNotIn("firstName", updates[0])  # a value it has is kept
        self.assertFalse(any("set-password" in s or "create " in s for s in scripts))


# --- preflight ---------------------------------------------------------------------------

class PreflightTest(unittest.TestCase):
    def fixtures(self, flags, mem_kb):
        d = Path(tempfile.mkdtemp())
        (d / "cpuinfo").write_text(f"processor\t: 0\nflags\t\t: fpu sse {flags}\n")
        (d / "meminfo").write_text(f"MemTotal:       {mem_kb} kB\n")
        return d

    def settings(self):
        install = Install(tempfile.mkdtemp())
        # Port 0 is always free: the host's own listeners (a Synedara install on it) never decide the result.
        return {**install.pins(), **install.defaults(), **{key: "0" for key in PORT_KEYS}}

    def test_problems_listed(self):
        d = self.fixtures("sse2", 4 * 1024 * 1024)
        runner = FakeRunner([(starts("docker", "info", "--format", "{{.ServerVersion}}"), result(1))])
        problems = preflight.run(self.settings(), runner, cpuinfo=d / "cpuinfo", meminfo=d / "meminfo")
        text = "\n".join(problems)
        self.assertIn("Docker daemon is not reachable", text)
        self.assertIn("AVX2", text)
        self.assertIn("RAM 4096 MB < 6144 MB", text)

    def test_without_docker_every_problem_is_listed_and_nothing_raises(self):
        d = self.fixtures("sse2", 4 * 1024 * 1024)

        def missing(args, kwargs):
            raise SynedaraError("command not found: docker")
        runner = FakeRunner([(starts("docker"), missing)])
        with mock.patch.object(preflight.shutil, "which", return_value=None), \
                mock.patch.object(preflight.shutil, "disk_usage", return_value=mock.Mock(free=1 * 1024**3)):
            problems = preflight.run(self.settings(), runner, cpuinfo=d / "cpuinfo", meminfo=d / "meminfo")
        text = "\n".join(problems)
        for expected in ("docker is not installed", "AVX2", "RAM 4096 MB", "free disk 1 GB"):
            self.assertIn(expected, text)
        self.assertEqual(runner.commands("docker"), [])

    def test_a_docker_daemon_that_does_not_answer_is_a_problem(self):
        d = self.fixtures("avx avx2", 16 * 1024 * 1024)

        def hangs(args, kwargs):
            raise SynedaraError(f"{' '.join(args[:3])} did not finish within {kwargs.get('timeout')} s")
        runner = FakeRunner([(starts("docker", "info"), hangs)])
        with mock.patch.object(preflight.shutil, "which", return_value="/usr/bin/docker"), \
                mock.patch.object(preflight.shutil, "disk_usage", return_value=mock.Mock(free=100 * 1024**3)):
            problems = preflight.run(self.settings(), runner, cpuinfo=d / "cpuinfo", meminfo=d / "meminfo")
        self.assertTrue(any("docker info" in p and "did not finish" in p for p in problems), problems)
        self.assertTrue(all(c.kwargs.get("timeout") for c in runner.calls))

    def test_ready(self):
        d = self.fixtures("avx avx2", 16 * 1024 * 1024)
        runner = FakeRunner([(starts("docker", "info", "--format", "{{.DockerRootDir}}"), result(stdout="/"))])
        with mock.patch.object(preflight.shutil, "disk_usage", return_value=mock.Mock(free=100 * 1024**3)), \
                mock.patch.object(preflight.shutil, "which", return_value="/usr/bin/docker"):
            problems = preflight.run(self.settings(), runner, cpuinfo=d / "cpuinfo", meminfo=d / "meminfo")
        self.assertEqual(problems, [])

    def test_only_listeners_not_held_are_checked(self):
        import socket
        d = self.fixtures("avx avx2", 16 * 1024 * 1024)
        runner = FakeRunner([(starts("docker", "info", "--format", "{{.DockerRootDir}}"), result(stdout="/"))])
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = str(busy.getsockname()[1])
            settings = {**self.settings(), "SYNEDARA_LAN_BIND": "127.0.0.1", "SYNEDARA_LAN_PORT": port}
            with mock.patch.object(preflight.shutil, "disk_usage", return_value=mock.Mock(free=100 * 1024**3)), \
                    mock.patch.object(preflight.shutil, "which", return_value="/usr/bin/docker"):
                held = preflight.run(settings, runner, cpuinfo=d / "cpuinfo", meminfo=d / "meminfo",
                                     held={port})
                free = preflight.run(settings, runner, cpuinfo=d / "cpuinfo", meminfo=d / "meminfo")
        self.assertEqual(held, [])  # the running stack holds it
        self.assertEqual(free, [f"LAN listener port 127.0.0.1:{port} is in use"])

    def test_every_listener_is_checked(self):
        names = [name for name, _, _ in preflight.listeners({**self.settings(), "SYNEDARA_ACCESS": "online"})]
        self.assertEqual(names, ["LAN listener", "Synedara Console", "enrollment listener", "public listener",
                                 "auth admin listener"])

    def test_port_in_use(self):
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            self.assertFalse(preflight.port_free("127.0.0.1", s.getsockname()[1]))


if __name__ == "__main__":
    unittest.main()


class RunnerProgressTest(unittest.TestCase):
    """SYN-41 AC-5: a long command says it is still running, with its words and never its arguments."""

    def test_a_long_command_reports_that_it_is_still_running(self):
        import contextlib
        import io
        from synedara_cli import util
        out = io.StringIO()
        with mock.patch.object(util, "HEARTBEAT", 0.1), contextlib.redirect_stdout(out):
            util.Runner().run([sys.executable, "-c", "import time; time.sleep(0.45)", "secret-looking-arg"])
        self.assertIn("still running", out.getvalue())
        self.assertNotIn("secret-looking-arg", out.getvalue())
        out = io.StringIO()
        with mock.patch.object(util, "HEARTBEAT", 0.1), contextlib.redirect_stdout(out):
            util.Runner().run([sys.executable, "-c", "pass"])
        self.assertEqual(out.getvalue(), "")
