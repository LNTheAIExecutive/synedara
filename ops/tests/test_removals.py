"""Preview, removals and rotations (guide Phase 7.1): configure --preview, --unset-*-setting, bank delete,
bank remove, webhook secret and OAuth password rotation, emptied DCR trusted hosts, schedule rewrite."""
import contextlib
import hashlib
import io
import json
import os
import shlex
import stat
from pathlib import Path
from unittest import mock

from synedara_cli import realm
from synedara_cli.banks import drift
from synedara_cli.api import Api
from synedara_cli.settings import Install
from synedara_cli.stack import Stack
from synedara_cli.util import read_env

from .support import TOKEN, FakeRunner, contains, result, starts
from .test_cli_lifecycle import InstallHarness, run_cli
from .test_ops_hardening import creates_destination

HOOK_URL = "https://hooks.synedara.test/notify"


def fingerprint(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(root).rglob("*")) if p.is_file() and "console" not in p.parts and p.name != ".lock"}


class Harness(InstallHarness):
    def cli(self, *argv):
        return run_cli(["--runtime-dir", str(self.runtime), *argv], self.runner)

    def banks_file(self, entries):
        path = Path(self.tmp.name, "banks.json")
        path.write_text(json.dumps(entries))
        return str(path)


class PreviewTest(Harness):
    def test_preview_writes_nothing_and_shows_the_diff(self):
        self.assertEqual(self.install("--engine-setting", "HINDSIGHT_API_LLM_OUTPUT_LANGUAGE=English")[0], 0)
        before = fingerprint(self.runtime)
        self.runner.calls.clear()
        self.engine.requests.clear()
        code, out, err = self.cli("configure", "--preview", "--set", "SYNEDARA_GUARD_RESET_WINDOW_MINUTES=60",
                                  "--bank", "test-c=third", "--remove-bank", "test-b",
                                  "--engine-setting", "HINDSIGHT_API_LLM_OUTPUT_LANGUAGE=German",
                                  "--unset-engine-setting", "HINDSIGHT_API_LLM_OUTPUT_LANGUAGE")
        self.assertEqual(code, 1)  # set and unset of one key in one run is refused
        self.assertIn("both set and unset", err)
        code, out, err = self.cli("configure", "--preview", "--set", "SYNEDARA_GUARD_RESET_WINDOW_MINUTES=60",
                                  "--bank", "test-c=third", "--remove-bank", "test-b",
                                  "--engine-setting", "HINDSIGHT_API_LLM_OUTPUT_LANGUAGE=German")
        self.assertEqual(code, 0, err)
        self.assertEqual(fingerprint(self.runtime), before, "the preview wrote to the runtime directory")
        self.assertEqual(self.runner.compose_actions(), [], "the preview started or changed containers")
        imports = [(p, q) for m, p, q, _ in self.engine.requests if p.endswith("/import")]
        self.assertIn(("/v1/default/banks/test-c/import", "dry_run=true"), imports)
        self.assertEqual({q for _, q in imports}, {"dry_run=true"})
        for line in ("SYNEDARA_GUARD_RESET_WINDOW_MINUTES: 120 -> 60",
                     "bank test-c: added to the list",
                     "bank test-b: removed from the list (its data is kept)",
                     "bank test-c: does not exist yet (created)",
                     "engine setting HINDSIGHT_API_LLM_OUTPUT_LANGUAGE: changed"):
            self.assertIn(line, out)
        self.assertIn("Preview only: nothing was changed.", out)

    def test_preview_masks_credential_values(self):
        self.assertEqual(self.install()[0], 0)
        env = Path(self.tmp.name, "engine.env")
        env.write_text("HINDSIGHT_API_OTEL_EXPORTER_HEADERS=a-telemetry-credential-value\n")
        env.chmod(0o600)
        code, out, err = self.cli("configure", "--preview", "--engine-env", str(env))
        self.assertEqual(code, 0, err)
        self.assertIn("engine setting HINDSIGHT_API_OTEL_EXPORTER_HEADERS: added", out)
        self.assertNotIn("a-telemetry-credential-value", out + err)

    def test_preview_needs_the_running_engine(self):
        self.assertEqual(self.install()[0], 0)
        self.engine.down = True
        self.runner.calls.clear()
        code, out, err = self.cli("configure", "--preview", "--bank", "test-c=")
        self.assertEqual(code, 1)
        self.assertIn("not running", err)
        self.assertEqual(self.runner.compose_actions(), [])


    def test_preview_refuses_what_configure_would_refuse(self):
        self.assertEqual(self.install()[0], 0)
        self.engine.banks["test-a"]["extra"] = {"matched_aliases": ["test-z"]}
        code, out, err = self.cli("configure", "--preview", "--bank", "test-z=")
        self.assertEqual(code, 1)
        self.assertIn("already aliases", err)
        code, out, err = self.cli("configure", "--preview", "--set", "SYNEDARA_AI=on", "--set",
                                  "SYNEDARA_LLM_PROVIDER=test-provider")
        self.assertEqual(code, 1)
        self.assertIn("ai=on needs", err)

    def test_preview_hides_values_that_may_carry_credentials(self):
        self.assertEqual(self.install()[0], 0)
        code, out, err = self.cli("configure", "--preview", "--engine-setting",
                                  "HINDSIGHT_API_OTEL_EXPORTER_OTLP_ENDPOINT=https://user:pw-value@otel.synedara.test",
                                  "--llm-setting", "HINDSIGHT_API_LLM_MODEL=model-name-value")
        self.assertEqual(code, 0, err)
        self.assertNotIn("pw-value", out)
        self.assertNotIn("model-name-value", out)
        self.assertIn("LLM setting HINDSIGHT_API_LLM_MODEL: added (value hidden)", out)


class LastCheckTest(Harness):
    def test_check_records_its_result(self):
        self.assertEqual(self.install()[0], 0)
        code, out, err = self.cli("check")
        record = json.loads((self.runtime / "last-check.json").read_text())
        self.assertEqual(record["failed"], code == 1)
        self.assertTrue(record["findings"])
        self.assertIn("time", record)
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime / "last-check.json").st_mode), 0o600)


class DifferencesTest(Harness):
    def test_check_records_each_difference_and_whether_it_is_accepted(self):
        self.assertEqual(self.install()[0], 0)
        self.engine.banks["test-a"].setdefault("config", {})["retain_mission"] = "edited in the admin UI"
        banks = Install(self.runtime).banks()
        banks[0]["template"] = {"version": "1", "bank": {"retain_mission": "from the file"}}
        Install(self.runtime).save_banks(banks)
        self.cli("check")
        record = json.loads((self.runtime / "last-check.json").read_text())
        [difference] = record["differences"]
        self.assertFalse(difference["accepted"])
        self.assertTrue(difference["line"].startswith("bank test-a: bank.retain_mission: file"))
        accept = self.runtime / "accept.txt"
        accept.write_text(difference["line"] + "\n")
        self.cli("check", "--accept-diff", str(accept))
        record = json.loads((self.runtime / "last-check.json").read_text())
        self.assertEqual(record["differences"], [{"line": difference["line"], "accepted": True}])
        # the live value changes again: the accepted line is no longer reported
        self.engine.banks["test-a"]["config"]["retain_mission"] = "edited once more"
        code, out, err = self.cli("check", "--accept-diff", str(accept))
        self.assertEqual(code, 1)
        record = json.loads((self.runtime / "last-check.json").read_text())
        [current] = record["differences"]  # the current difference is still reported, not lost
        self.assertIn("edited once more", current["line"])
        refusal = [f["message"] for f in record["findings"] if "--accept-diff" in f["message"]]
        self.assertTrue(refusal and not refusal[0].startswith("engine API"), refusal)


class UnsetTest(Harness):
    def test_unset_removes_a_pass_through_setting(self):
        self.assertEqual(self.install("--engine-setting", "HINDSIGHT_API_LLM_OUTPUT_LANGUAGE=English",
                                      "--engine-setting", "HINDSIGHT_API_RETAIN_CHUNK_SIZE=4000")[0], 0)
        self.runner.calls.clear()
        code, out, err = self.cli("configure", "--unset-engine-setting", "HINDSIGHT_API_LLM_OUTPUT_LANGUAGE")
        self.assertEqual(code, 0, err)
        self.assertEqual(read_env(self.runtime / "engine.env"), {"HINDSIGHT_API_RETAIN_CHUNK_SIZE": "4000"})
        self.assertIn(["up", "-d", "--remove-orphans"], [a[:3] for a in self.runner.compose_actions()])

    def test_unset_of_an_llm_setting(self):
        llm = Path(self.tmp.name, "llm.env")
        llm.write_text("HINDSIGHT_API_LLM_MODEL=model-a\nHINDSIGHT_API_LLM_1_MODEL=model-b\n")
        llm.chmod(0o600)
        self.assertEqual(self.install("--llm-env", str(llm))[0], 0)
        code, out, err = self.cli("configure", "--unset-llm-setting", "HINDSIGHT_API_LLM_1_MODEL")
        self.assertEqual(code, 0, err)
        self.assertEqual(read_env(self.runtime / "engine-llm.env"), {"HINDSIGHT_API_LLM_MODEL": "model-a"})

    def test_unsetting_a_codex_home_removes_its_login(self):
        login = Path(self.tmp.name, "codex-login")
        login.mkdir()
        (login / "auth.json").write_text(json.dumps({"tokens": {"refresh_token": "r"}}))
        llm_env = Path(self.tmp.name, "llm.env")
        llm_env.write_text("HINDSIGHT_API_LLM_1_PROVIDER=openai-codex\n")
        llm_env.chmod(0o600)
        self.assertEqual(self.install("--llm-env", str(llm_env), "--codex-login", f"1={login}")[0], 0)
        self.assertEqual(json.loads((self.runtime / "state.json").read_text())["codex_logins"], ["1"])
        code, out, err = self.cli("configure", "--unset-llm-setting", "HINDSIGHT_API_LLM_1_PROVIDER",
                                  "--unset-llm-setting", "HINDSIGHT_API_LLM_1_CODEX_HOME")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads((self.runtime / "state.json").read_text())["codex_logins"], [])
        self.assertFalse((self.runtime / "llm" / "codex-1").exists())
        self.assertIn("Codex login(s) removed: 1", out)

    def test_unset_of_a_setting_that_is_not_set_is_refused(self):
        self.assertEqual(self.install()[0], 0)
        before = fingerprint(self.runtime)
        code, out, err = self.cli("configure", "--unset-engine-setting", "HINDSIGHT_API_NOT_SET")
        self.assertEqual(code, 1)
        self.assertIn("HINDSIGHT_API_NOT_SET is not set", err)
        self.assertEqual(fingerprint(self.runtime), before)


class RotationTest(Harness):
    def install_with_hook(self):
        secrets = Path(self.tmp.name, "import.env")
        secrets.write_text(f"SYNEDARA_TENANT_API_KEY={TOKEN}\nSYNEDARA_WEBHOOK_SECRET_HOOK=first-signing-secret\n")
        banks = self.banks_file([{"id": "test-a", "webhooks": [{"url": HOOK_URL,
                                                               "secret_key": "SYNEDARA_WEBHOOK_SECRET_HOOK"}]}])
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "install", "--no-schedule",
                                  "--set", f"SYNEDARA_LAN_PORT={self.engine.port}", "--banks-file", banks,
                                  "--secrets-file", str(secrets)], self.runner)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.engine.webhooks["test-a"][0]["secret"], "first-signing-secret")

    def test_a_changed_webhook_secret_reaches_the_engine(self):
        self.install_with_hook()
        new = Path(self.tmp.name, "rotate.env")
        new.write_text("SYNEDARA_WEBHOOK_SECRET_HOOK=second-signing-secret\n")
        self.engine.requests.clear()
        code, out, err = self.cli("configure", "--secrets-file", str(new))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.engine.webhooks["test-a"][0]["secret"], "second-signing-secret")
        self.assertNotIn("second-signing-secret", out + err)
        self.assertIn("webhook signing secret SYNEDARA_WEBHOOK_SECRET_HOOK rotated", out)
        self.engine.requests.clear()
        code, out, err = self.cli("configure", "--secrets-file", str(new))  # same value again: no PATCH
        self.assertEqual(code, 0, err)
        self.assertEqual([r for r in self.engine.requests if r[0] == "PATCH"], [])

    def crontab(self, text=""):
        """A crontab the fake keeps: `crontab -l` answers what `crontab -` wrote."""
        tab = {"text": text}
        self.runner.on(lambda a: a == ["crontab", "-l"],
                       lambda a, k: result(stdout=tab["text"]) if tab["text"] else result(1, stderr="no crontab"))
        self.runner.on(lambda a: a == ["crontab", "-"], lambda a, k: (tab.update(text=k["input_text"]), result())[1])
        return tab

    def writes(self):
        return [c.kwargs["input_text"] for c in self.runner.calls if c.args == ["crontab", "-"]]

    def test_schedule_is_rewritten_when_its_settings_change(self):
        tab = self.crontab()
        self.assertEqual(self.install("--schedule")[0], 0)
        self.assertIn("--source schedule guard", tab["text"])
        self.runner.calls.clear()
        code, out, err = self.cli("configure", "--set", "SYNEDARA_SCHEDULE_GUARD=15 2 * * *")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.writes()), 1)
        self.assertIn("15 2 * * * ", tab["text"])
        self.runner.calls.clear()
        code, out, err = self.cli("configure", "--bank", "test-c=")  # schedule settings unchanged
        self.assertEqual(code, 0, err)
        self.assertEqual(self.writes(), [])

    def test_crontab_lines_of_an_earlier_version_are_rewritten(self):
        tab = self.crontab()
        self.assertEqual(self.install("--schedule")[0], 0)
        tab["text"] = tab["text"].replace(" --source schedule", "")  # lines written before the change log
        self.runner.calls.clear()
        self.assertEqual(self.cli("configure", "--bank", "test-c=")[0], 0)
        self.assertEqual(len(self.writes()), 1)
        self.assertIn("--source schedule", tab["text"])

    def test_a_rotation_survives_a_configure_that_stops_after_saving(self):
        self.install_with_hook()
        self.engine.banks["test-a"].setdefault("config", {})["reflect_mission"] = "changed live"  # a diff to refuse
        banks = self.banks_file([{"id": "test-a", "mission": "wanted", "webhooks": [
            {"url": HOOK_URL, "secret_key": "SYNEDARA_WEBHOOK_SECRET_HOOK"}]}])
        new = Path(self.tmp.name, "rotate.env")
        new.write_text("SYNEDARA_WEBHOOK_SECRET_HOOK=second-signing-secret\n")
        code, out, err = self.cli("configure", "--banks-file", banks, "--secrets-file", str(new))
        self.assertEqual(code, 2, err)  # the bank difference is not accepted: stops after saving
        self.assertEqual(self.engine.webhooks["test-a"][0]["secret"], "first-signing-secret")
        code, out, err = self.cli("configure", "--accept-bank-diff")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.engine.webhooks["test-a"][0]["secret"], "second-signing-secret")
        self.assertEqual(json.loads((self.runtime / "state.json").read_text())["pending"], {})

    def test_no_schedule_is_written_when_none_is_installed(self):
        self.assertEqual(self.install()[0], 0)
        self.runner.calls.clear()
        code, out, err = self.cli("configure", "--set", "SYNEDARA_SCHEDULE_GUARD=15 2 * * *")
        self.assertEqual(code, 0, err)
        self.assertEqual([c for c in self.runner.calls if c.args == ["crontab", "-"]], [])


class OnlineRotationTest(Harness):
    ONLINE = ("--set", "SYNEDARA_ACCESS=online", "--set", "SYNEDARA_MCP_HOSTNAME=mcp.synedara.test",
              "--set", "SYNEDARA_AUTH_HOSTNAME=auth.synedara.test", "--set", "SYNEDARA_MCP_URL=https://mcp.synedara.test",
              "--set", "SYNEDARA_AUTH_URL=https://auth.synedara.test",
              "--set", "SYNEDARA_AUTH_ADMIN_URL=http://localhost:8752", "--set", "SYNEDARA_MCP_DEFAULT_BANK=test-a")

    def test_a_changed_oauth_password_reaches_the_realm_even_after_a_failure(self):
        with mock.patch("synedara_cli.realm.ensure_realm") as realm_step, \
                mock.patch("synedara_cli.lifecycle.check_mcp_edge"):
            self.assertEqual(self.install(*self.ONLINE)[0], 0)
            new = Path(self.tmp.name, "password.env")
            new.write_text("SYNEDARA_MCP_OAUTH_USER_PASSWORD=a-new-oauth-password\n")
            realm_step.side_effect = realm.SynedaraError("auth not ready")
            self.assertEqual(self.cli("configure", "--secrets-file", str(new))[0], 1)
            self.assertIs(realm_step.call_args.kwargs["password_changed"], True)
            realm_step.side_effect = None
            self.assertEqual(self.cli("configure")[0], 0)  # nothing new given: the pending change still applies
            self.assertIs(realm_step.call_args.kwargs["password_changed"], True)
            self.assertEqual(self.cli("configure")[0], 0)
            self.assertIs(realm_step.call_args.kwargs["password_changed"], False)


class BankRemoveTest(Harness):
    def setUp(self):
        super().setUp()
        banks = self.banks_file([{"id": "test-a", "template": {"version": "1", "directives": [
            {"name": "be brief", "content": "Answer briefly."}]}, "webhooks": [{"url": HOOK_URL}]},
            {"id": "test-b"}])
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "install", "--no-schedule",
                                  "--set", f"SYNEDARA_LAN_PORT={self.engine.port}", "--banks-file", banks,
                                  "--secrets-file", str(self.secrets)], self.runner)
        self.assertEqual(code, 0, err)
        self.engine.models.setdefault("test-a", {})["page-1"] = {"id": "page-1", "name": "Page", "source_query": "q"}

    def live_drift(self):
        install = Install(self.runtime)
        return drift(Api.for_install(install), install.banks())

    def test_items_are_removed_from_the_file_and_live(self):
        code, out, err = self.cli("bank", "remove", "test-a", "--mental-model", "page-1", "--directive", "be brief",
                                  "--webhook", HOOK_URL, "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.engine.models["test-a"], {})
        self.assertEqual(self.engine.directives["test-a"], {})
        self.assertEqual(self.engine.webhooks["test-a"], [])
        entry = next(b for b in Install(self.runtime).banks() if b["id"] == "test-a")
        self.assertNotIn("webhooks", entry)
        self.assertNotIn("directives", entry.get("template", {}))
        lines, unmanaged = self.live_drift()
        self.assertEqual((lines, unmanaged), ([], []))

    def test_preview_and_missing_confirmation_change_nothing(self):
        before = fingerprint(self.runtime)
        for extra, code_wanted in ((["--preview"], 0), ([], 1)):
            code, out, err = self.cli("bank", "remove", "test-a", "--directive", "be brief", *extra)
            self.assertEqual(code, code_wanted, err)
            self.assertIn("directive 'be brief': removed", out)
            self.assertEqual(list(self.engine.directives["test-a"]), ["be brief"])
            self.assertEqual(fingerprint(self.runtime), before)

    def test_a_repeated_item_is_removed_once(self):
        code, out, err = self.cli("bank", "remove", "test-a", "--directive", "be brief", "--directive", "be brief",
                                  "--yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.engine.directives["test-a"], {})

    def test_an_unknown_item_is_refused(self):
        code, out, err = self.cli("bank", "remove", "test-a", "--mental-model", "no-such-page", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("no-such-page", err)

    def test_remove_unlisted_items_only_where_asked(self):
        code, out, err = self.cli("configure", "--preview", "--remove-unlisted-items", "test-a")
        self.assertEqual(code, 0, err)
        self.assertIn("bank test-a: mental_model page-1: removed (not in the banks file)", out)
        self.assertIn("page-1", self.engine.models["test-a"])  # a preview deletes nothing
        code, out, err = self.cli("configure", "--accept-bank-diff")
        self.assertEqual(code, 0, err)
        self.assertIn("page-1", self.engine.models["test-a"])  # without the option, nothing omitted is deleted
        code, out, err = self.cli("configure", "--remove-unlisted-items", "test-a", "--accept-bank-diff")
        self.assertEqual(code, 0, err)
        self.assertNotIn("page-1", self.engine.models["test-a"])
        self.assertEqual(list(self.engine.directives["test-a"]), ["be brief"])  # named in the file: kept
        self.assertEqual(len(self.engine.webhooks["test-a"]), 1)
        self.assertEqual(self.live_drift(), ([], []))

    def test_settings_the_file_does_not_name_are_reset_only_where_asked(self):
        banks = Install(self.runtime).banks()
        banks[0]["template"]["bank"] = {"retain_mission": "Decisions."}
        Install(self.runtime).save_banks(banks)
        self.assertEqual(self.cli("configure", "--accept-bank-diff")[0], 0)
        self.engine.banks["test-a"]["config"]["enable_observations"] = False  # set in the admin UI only
        code, out, err = self.cli("configure", "--preview", "--remove-unlisted-items", "test-a")
        self.assertEqual(code, 0, err)
        self.assertIn("bank test-a: bank.enable_observations: removed (not in the banks file; the engine's default "
                      "applies)", out)
        self.assertFalse(self.engine.banks["test-a"]["config"]["enable_observations"])  # a preview changes nothing
        self.assertEqual(self.cli("configure", "--accept-bank-diff")[0], 0)
        self.assertIn("enable_observations", self.engine.banks["test-a"]["config"])  # not asked: left as is
        code, out, err = self.cli("configure", "--remove-unlisted-items", "test-a", "--accept-bank-diff")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.engine.banks["test-a"]["config"], {"retain_mission": "Decisions."})
        self.assertEqual(self.live_drift(), ([], []))

    def test_adopt_writes_the_live_bank_into_the_file(self):
        self.engine.models["test-a"].clear()  # the stub keeps partial items; the engine exports them in full
        banks = Install(self.runtime).banks()
        banks[0]["purpose"] = "Team A"
        banks[0]["webhooks"][0]["secret_key"] = "SYNEDARA_WEBHOOK_SECRET_X"
        Install(self.runtime).save_banks(banks)
        self.engine.banks["test-a"].setdefault("config", {})["retain_mission"] = "changed in the admin UI"
        self.engine.banks["test-a"]["name"] = "Team A — renamed in the admin UI"
        self.assertTrue(any("retain_mission" in line for line in self.live_drift()[1]))  # not in the file yet
        self.assertTrue(any("name not in the banks file" in line for line in self.live_drift()[1]))
        code, out, err = self.cli("bank", "adopt", "test-a")
        self.assertEqual(code, 0, err)
        entry = next(b for b in Install(self.runtime).banks() if b["id"] == "test-a")
        self.assertEqual(entry["template"]["bank"]["retain_mission"], "changed in the admin UI")
        self.assertEqual(entry["name"], "Team A — renamed in the admin UI")
        self.assertEqual(entry["purpose"], "Team A")
        self.assertEqual(entry["webhooks"][0]["secret_key"], "SYNEDARA_WEBHOOK_SECRET_X")
        lines, unmanaged = self.live_drift()
        self.assertEqual(lines, [])
        self.assertFalse(any("retain_mission" in line for line in unmanaged))

    def test_a_failed_delete_leaves_the_file(self):
        before = fingerprint(self.runtime)
        self.engine.fail_deletes.add(("directive", "directive-be brief"))
        code, out, err = self.cli("bank", "remove", "test-a", "--directive", "be brief", "--webhook", HOOK_URL,
                                  "--yes")
        self.assertEqual(code, 1)
        self.assertIn("be brief", err)
        self.assertEqual(fingerprint(self.runtime), before)


class BankDeleteTest(Harness):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.install()[0], 0)
        self.runner.on(starts("docker", "cp"), creates_destination)
        self.runner.calls.clear()
        self.engine.requests.clear()

    def test_export_then_unlist_then_delete(self):
        order = []
        self.runner.on(contains("export-bank"), lambda a, k: (order.append("export"), result())[1])
        self.runner.on(lambda a: a[:2] == ["docker", "compose"] and "up" in a,
                       lambda a, k: (order.append(("unlist", "test-b" in self.engine.banks)), result())[1])
        code, out, err = self.cli("bank", "delete", "test-b", "--yes", "--confirm-id", "test-b")
        self.assertEqual(code, 0, err)
        self.assertEqual(order, ["export", ("unlist", True)])  # still there when unlisted: deleted after
        deletes = [p for m, p, _, _ in self.engine.requests if m == "DELETE"]
        self.assertEqual(deletes, ["/v1/default/banks/test-b"])
        self.assertEqual(read_env(self.runtime / "settings.env")["SYNEDARA_BANKS"], "test-a")
        self.assertEqual(set(read_env(self.runtime / "settings.env")), {"SYNEDARA_LAN_PORT", "SYNEDARA_BANKS"})
        self.assertNotIn("test-b", self.engine.banks)
        self.assertIn("data export", out)

    def test_differences_of_other_banks_neither_block_nor_change(self):
        self.engine.banks["test-a"].setdefault("config", {})["reflect_mission"] = "changed live"
        code, out, err = self.cli("bank", "delete", "test-b", "--yes", "--confirm-id", "test-b")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.engine.banks["test-a"]["config"]["reflect_mission"], "changed live")
        self.assertNotIn("test-b", self.engine.banks)

    def test_a_delete_that_stopped_half_way_is_finished_by_running_it_again(self):
        answers = iter([result(1, stderr="compose failed")])
        self.runner.on(lambda a: a[:2] == ["docker", "compose"] and "up" in a, lambda a, k: next(answers, result()))
        code, out, err = self.cli("bank", "delete", "test-b", "--yes", "--confirm-id", "test-b")
        self.assertEqual(code, 1)
        self.assertIn("run `synedara bank delete test-b` again", err)
        self.assertIn("test-b", self.engine.banks)
        code, out, err = self.cli("bank", "delete", "test-b", "--yes", "--confirm-id", "test-b")
        self.assertEqual(code, 0, err)
        self.assertNotIn("test-b", self.engine.banks)

    def test_a_bank_removed_from_the_list_earlier_can_be_deleted(self):
        self.assertEqual(self.cli("configure", "--remove-bank", "test-b")[0], 0)
        code, out, err = self.cli("bank", "delete", "test-b", "--yes", "--confirm-id", "test-b")
        self.assertEqual(code, 0, err)
        self.assertNotIn("test-b", self.engine.banks)
        self.assertIn("bank test-b: deleted with all its data", out)

    def test_release_workers_on_its_own(self):
        self.runner.on(contains("worker-status"), result(stdout="Worker: other-host-worker (2 task(s))\n"))
        code, out, err = self.cli("release-workers", "--yes")
        self.assertEqual(code, 0, err)
        self.assertTrue(any("decommission-worker" in c and "other-host-worker" in c
                            for c in self.runner.commands("docker", "exec")))

    def test_refusals_change_nothing(self):
        before = fingerprint(self.runtime)
        cases = [(("bank", "delete", "test-b"), "needs confirmation"),
                 (("bank", "delete", "test-b", "--yes", "--confirm-id", "test-a"), "does not match"),
                 (("bank", "delete", "test-z", "--yes", "--confirm-id", "test-z"), "not on the list")]
        for argv, message in cases:
            code, out, err = self.cli(*argv)
            self.assertNotEqual(code, 0, argv)
            self.assertIn(message, err)
        self.assertEqual(fingerprint(self.runtime), before)
        self.assertEqual(self.runner.commands("docker", "exec"), [])
        self.assertEqual([r for r in self.engine.requests if r[0] == "DELETE"], [])

    def test_the_last_bank_is_never_deleted(self):
        self.assertEqual(self.cli("bank", "delete", "test-b", "--yes", "--confirm-id", "test-b")[0], 0)
        code, out, err = self.cli("bank", "delete", "test-a", "--yes", "--confirm-id", "test-a")
        self.assertEqual(code, 1)
        self.assertIn("last bank", err)
        self.assertIn("test-a", self.engine.banks)

    def test_a_failed_export_deletes_nothing(self):
        self.runner.on(contains("export-bank"), result(1, stderr="export failed"))
        code, out, err = self.cli("bank", "delete", "test-b", "--yes", "--confirm-id", "test-b")
        self.assertEqual(code, 1)
        self.assertIn("test-b", self.engine.banks)
        self.assertEqual(read_env(self.runtime / "settings.env")["SYNEDARA_BANKS"], "test-a,test-b")

    def test_preview_shows_the_plan(self):
        before = fingerprint(self.runtime)
        code, out, err = self.cli("bank", "delete", "test-b", "--preview")
        self.assertEqual(code, 0, err)
        self.assertIn("bank test-b: removed from the list, then deleted with all its data", out)
        self.assertEqual(fingerprint(self.runtime), before)
        self.assertEqual(self.runner.commands("docker", "exec"), [])


class OnlineBankDeleteTest(Harness):
    def setUp(self):
        super().setUp()
        for target in ("synedara_cli.realm.ensure_realm", "synedara_cli.lifecycle.check_mcp_edge"):
            patcher = mock.patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.assertEqual(self.install(
            "--set", "SYNEDARA_ACCESS=online", "--set", "SYNEDARA_MCP_HOSTNAME=mcp.synedara.test",
            "--set", "SYNEDARA_AUTH_HOSTNAME=auth.synedara.test", "--set", "SYNEDARA_MCP_URL=https://mcp.synedara.test",
            "--set", "SYNEDARA_AUTH_URL=https://auth.synedara.test",
            "--set", "SYNEDARA_AUTH_ADMIN_URL=http://localhost:8752",
            "--set", "SYNEDARA_MCP_DEFAULT_BANK=test-b")[0], 0)

    def test_the_default_bank_for_web_assistants_is_never_deleted(self):
        code, out, err = self.cli("bank", "delete", "test-b", "--yes", "--confirm-id", "test-b")
        self.assertEqual(code, 1)
        self.assertIn("SYNEDARA_MCP_DEFAULT_BANK", err)
        self.assertIn("test-b", self.engine.banks)


class RealmTest(Harness):
    """ensure_realm against kcadm answers of an existing realm."""

    SETTINGS = {"SYNEDARA_REALM": "synedara", "SYNEDARA_MCP_URL": "https://mcp.synedara.test",
                "SYNEDARA_AUTH_HOSTNAME": "auth.synedara.test",
                "SYNEDARA_DCR_TRUSTED_HOSTS": ""}
    SECRETS = {"SYNEDARA_KC_ADMIN_USER": "admin", "SYNEDARA_KC_ADMIN_PASSWORD": "p1",
               "SYNEDARA_MCP_OAUTH_USER_PASSWORD": "p2"}

    def kcadm_runner(self, trusted, scopes_policy=None, client_scopes=()):
        policy = {"id": "policy-1", "providerId": "trusted-hosts", "subType": "anonymous",
                  "config": {"trusted-hosts": trusted}}
        components = [policy] + ([scopes_policy] if scopes_policy else [])
        listed = [{"id": "scope-1", "name": realm.SCOPE}] + [{"id": f"s-{n}", "name": n} for n in client_scopes]
        answers = [("get realms/", result()),
                   ("get client-scopes", result(stdout=json.dumps(listed))),
                   ("default-default-client-scopes", result(stdout=json.dumps([{"id": "scope-1"}]))),
                   ("get users", result(stdout=json.dumps([{"id": "user-1", "username": realm.MCP_USER}]))),
                   ("get components", result(stdout=json.dumps(components)))]
        runner = FakeRunner()
        for text, answer in answers:
            runner.on(contains(text), answer)
        return runner

    def scripts(self, runner):
        return [args[-1] for args in runner.commands("docker", "exec")]

    def test_a_changed_password_is_set_on_the_existing_user(self):
        for changed in (False, True):
            runner = self.kcadm_runner(["a.test"])
            realm.ensure_realm(Stack(Install(self.runtime), runner), self.SETTINGS, self.SECRETS,
                               password_changed=changed)
            resets = [s for s in self.scripts(runner) if "set-password" in s]
            self.assertEqual(len(resets), 1 if changed else 0, changed)
            if changed:
                self.assertNotIn("p2", resets[0])  # the password travels as env, never in argv

    def test_emptied_trusted_hosts_are_cleared(self):
        runner = self.kcadm_runner(["a.test", "b.test"])
        realm.ensure_realm(Stack(Install(self.runtime), runner), self.SETTINGS, self.SECRETS)
        updates = [s for s in self.scripts(runner) if "update components/policy-1" in s]
        self.assertEqual(len(updates), 1)
        self.assertIn('"trusted-hosts": []', updates[0])
        runner = self.kcadm_runner([])  # already empty: nothing to write
        realm.ensure_realm(Stack(Install(self.runtime), runner), self.SETTINGS, self.SECRETS)
        self.assertEqual([s for s in self.scripts(runner) if "update components" in s], [])

    def test_web_assistants_may_register_with_every_advertised_scope(self):
        """Assistants register asking for every scope in the realm's scopes_supported (openid and each client
        scope, service_account included); Keycloak's default Allowed Client Scopes policy refuses openid and
        any scope that is not a realm default, so the registration fails before sign-in."""
        default = {"id": "policy-2", "providerId": "allowed-client-templates", "subType": "anonymous",
                   "config": {"allow-default-scopes": ["true"]}}
        advertised = ["openid", "basic", "service_account", realm.SCOPE]
        for trusted in ([], ["a.test"]):
            runner = self.kcadm_runner(trusted, json.loads(json.dumps(default)), ("service_account", "basic"))
            settings = {**self.SETTINGS, "SYNEDARA_DCR_TRUSTED_HOSTS": ",".join(trusted)}
            with contextlib.redirect_stdout(io.StringIO()):
                realm.ensure_realm(Stack(Install(self.runtime), runner), settings, self.SECRETS)
            updates = [s for s in self.scripts(runner) if "update components/policy-2" in s]
            self.assertEqual(len(updates), 1, trusted)
            body = json.loads(shlex.split(updates[0].split(" -b ", 1)[1])[0])
            self.assertEqual(sorted(body["config"]["allowed-client-scopes"]), sorted(advertised))
            self.assertEqual(body["config"]["allow-default-scopes"], ["true"])
        allowed = {**default, "config": {**default["config"], "allowed-client-scopes": advertised}}
        runner = self.kcadm_runner([], allowed, ("service_account", "basic"))  # already allowed: nothing to write
        with contextlib.redirect_stdout(io.StringIO()):
            realm.ensure_realm(Stack(Install(self.runtime), runner), self.SETTINGS, self.SECRETS)
        self.assertEqual([s for s in self.scripts(runner) if "update components/policy-2" in s], [])
