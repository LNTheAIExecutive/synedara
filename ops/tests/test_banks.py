"""The banks file with full bank configuration (guide 6.1): parsing, validation, apply, idempotence,
differences, export and drift, against the stub engine."""
import importlib
import importlib.metadata
import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli import banks as bankfile, lifecycle
from synedara_cli.operations import Findings, check_bank_drift
from synedara_cli.settings import Install, validate_banks
from synedara_cli.util import SynedaraError, read_env

from .support import TEMPLATE_SCHEMA, TOKEN, FakeRunner, StubEngine, no_console, result, runtime_dir, secrets_in
from .test_cli_lifecycle import WEIGHTS, docker_rules, run_cli

TEMPLATE = {
    "version": "1",
    "bank": {"retain_mission": "Extract decisions.", "retain_extraction_mode": "verbose",
             "enable_auto_consolidation": False, "disposition_skepticism": 4},
    "directives": [{"name": "Cite sources", "content": "Always name the source.", "priority": 5}],
}
HOOK_SECRET = "test-webhook-signing-secret-value"
NAME = "Team A \u2014 notes"


class ParsingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = runtime_dir()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, banks):
        path = self.dir / "banks.json"
        path.write_text(json.dumps(banks))
        return path

    def test_template_path_is_relative_to_the_banks_file_and_stored_inline(self):
        (self.dir / "templates").mkdir()
        (self.dir / "templates" / "a.json").write_text(json.dumps(TEMPLATE))
        loaded = bankfile.load_file(self.write([{"id": "test-a", "template": "templates/a.json"}]))
        self.assertEqual(loaded, [{"id": "test-a", "template": TEMPLATE}])

    def test_missing_template_file(self):
        with self.assertRaisesRegex(SynedaraError, "cannot read template"):
            bankfile.load_file(self.write([{"id": "test-a", "template": "nope.json"}]))

    def test_id_and_mission_only_keeps_working(self):
        banks = [{"id": "test-a", "mission": "m"}, {"id": "test-b", "mission": ""}]
        validate_banks(banks)
        self.assertEqual(bankfile.desired_manifest(banks[0]), {"version": "1", "bank": {"reflect_mission": "m"}})
        self.assertIsNone(bankfile.desired_manifest(banks[1]))  # an empty mission sets nothing

    def refused(self, entry, text):
        with self.assertRaises(SynedaraError) as e:
            validate_banks([entry])
        self.assertIn(text, str(e.exception))

    def test_refusals(self):
        self.refused({"id": "test-a", "misison": "typo"}, "unknown key 'misison'")
        self.refused({"id": "test-a", "mission": "a", "template": {"version": "1", "bank": {"reflect_mission": "b"}}},
                     "mission and template bank.reflect_mission differ")
        self.refused({"id": "test-a", "page_trigger": "hourly"}, "page_trigger must be one of nightly, manual")
        self.refused({"id": "test-a", "template": 3}, "template must be a manifest object")
        self.refused({"id": "test-a", "webhooks": [{"url": "https://h.test/x"}, {"url": "https://h.test/x"}]},
                     "listed twice")
        self.refused({"id": "test-a", "webhooks": [{"url": "https://h.test/x", "secret": "inline"}]},
                     "unknown key 'secret'")
        self.refused({"id": "test-a", "webhooks": [{"url": "https://h.test/x", "secret_key": "OTHER"}]},
                     "SYNEDARA_WEBHOOK_SECRET_")
        self.refused({"id": "test-a", "webhooks": [{"url": "https://h.test/x", "secret_key":
                                                    "SYNEDARA_WEBHOOK_SECRET_X=a\nSYNEDARA_TENANT_API_KEY"}]},
                     "SYNEDARA_WEBHOOK_SECRET_")
        self.refused({"id": "test-a", "webhooks": [{"url": "https://h.test/x", "http_config": {"verb": "GET"}}]},
                     "http_config takes only")
        self.refused({"id": 7}, "invalid bank id")
        self.refused({"id": "test-a", "purpose": "Team\x00A"}, "control characters")
        self.refused({"id": "test-a", "mission": "Notes\x1b[31m"}, "control characters")
        self.refused({"id": "test-a", "template": {"version": "1", "mental_models": ["m"]}},
                     "every mental model needs an id")
        self.refused({"id": "test-a", "template": {"version": "1", "mental_models": {"id": "m"}}},
                     "mental_models must be a list")
        self.refused({"id": "test-a", "template": {"version": "1", "directives": [{"content": "c"}]}},
                     "every directive needs a name")
        self.refused({"id": "test-a", "mission": "m", "template": {"version": "1", "bank": "x"}},
                     "template bank must be an object")
        self.refused({"id": "test-a", "name": 5}, "name must be text")
        self.refused({"id": "test-a", "name": "  "}, "name must not be empty")
        self.refused({"id": "test-a", "name": "Team A\nnotes"}, "name must be one line")
        self.refused({"id": "test-a", "name": "Team\x1bA"}, "control characters")
        validate_banks([{"id": "test-a", "name": "Team A \u2014 notes"}])
        validate_banks([{"id": "test-a", "template": {"version": "1", "mental_models": None, "directives": None}}])
        # the same mission in both places is fine
        validate_banks([{"id": "test-a", "mission": "a", "template": {"version": "1", "bank": {"reflect_mission": "a"}}}])

    def test_webhook_refusals(self):
        """What the engine would refuse only at creation, after the bank import (upstream has no webhook
        dry run), and what it would store silently but never deliver, is refused before anything is applied."""
        def hook(**fields):
            return {"id": "test-a", "webhooks": [{"url": "https://hooks.test/x", **fields}]}
        self.refused(hook(url="ftp://hooks.test/x"), "scheme must be http or https")
        self.refused(hook(url="https:///x"), "must include a host")
        self.refused(hook(url="https://hooks.test:99999/x"), "invalid webhook URL")
        self.refused(hook(url="https://hooks.test/x\n"), "non-printable")
        self.refused(hook(event_types=["retain.complete"]), "unknown event type 'retain.complete'")
        self.refused(hook(http_config={"method": "PUT"}), "method must be GET or POST")
        self.refused(hook(http_config={"timeout_seconds": 0}), "timeout_seconds must be a positive whole number")
        self.refused(hook(http_config={"headers": {"X-Token": 5}}), "headers values must be text")
        # a printed (masked) export applied as a banks file would overwrite the real values
        self.refused(hook(http_config={"headers": {"X-Token": "<redacted>"}}), "masked value")
        self.refused(hook(url="https://hooks.test/<redacted:0a1b2c3d>"), "masked value")
        validate_banks([hook(event_types=["retain.completed", "consolidation.completed", "memory_defense.triggered"],
                             http_config={"method": "GET", "timeout_seconds": 5, "params": {"k": "v"}})])
        # the engine delivers GET case-insensitively and reads the timeout as a whole number
        validate_banks([hook(http_config={"method": "get", "timeout_seconds": 30.0})])
        self.refused(hook(http_config={"timeout_seconds": 2.5}), "timeout_seconds must be a positive whole number")

    def test_private_destinations_follow_the_engine_allowlist(self):
        bank = {"id": "test-a", "webhooks": [{"url": "http://10.0.0.5:8080/hook"}, {"url": "http://[::1]/h"},
                                             {"url": "http://2130706433/h"}, {"url": "http://[::ffff:127.0.0.1]/h"},
                                             {"url": "http://100.64.1.1/h"}, {"url": "https://hooks.test/h"}]}
        problems = bankfile.webhook_destination_problems(bank, "")
        self.assertEqual(len(problems), 5, problems)
        self.assertTrue(all("private/loopback/link-local" in p for p in problems), problems)
        allowed = "10.0.0.0/8, ::1,2130706433,::ffff:127.0.0.1,100.64.0.0/10"
        self.assertEqual(bankfile.webhook_destination_problems(bank, allowed), [])
        self.assertIn("http://[::1]/<redacted:", problems[1])

    def test_bank_option_sets_the_mission_and_keeps_the_rest(self):
        banks = [{"id": "test-a", "template": TEMPLATE, "purpose": "p"}]
        merged = bankfile.merge_mission(banks, "test-a", "new")
        self.assertEqual(merged, [{"id": "test-a", "template": TEMPLATE, "purpose": "p", "mission": "new"}])
        self.assertEqual(bankfile.merge_mission([], "test-b", "x"), [{"id": "test-b", "mission": "x"}])


class SchemaTest(unittest.TestCase):
    def test_unknown_keys_at_every_level(self):
        manifest = {"version": "1", "bank": {"retain_mision": "x", "retain_strategies": {"any": {"free": 1}}},
                    "mental_models": [{"id": "m", "name": "n", "source_query": "q", "trigger": {"refresh_crn": "x"}}],
                    "directives": [{"name": "d", "content": "c", "weight": 1}], "webhooks": []}
        self.assertEqual(sorted(bankfile.unknown_keys(manifest, TEMPLATE_SCHEMA)), [
            "template.bank: unknown key 'retain_mision'",
            "template.directives[0]: unknown key 'weight'",
            "template.mental_models[0].trigger: unknown key 'refresh_crn'",
            "template: unknown key 'webhooks'",
        ])
        self.assertEqual(bankfile.unknown_keys(TEMPLATE, TEMPLATE_SCHEMA), [])

    def test_defaults_follow_upstream(self):
        defs = TEMPLATE_SCHEMA["$defs"]
        model = bankfile.with_defaults({"id": "m", "name": "n", "source_query": "q",
                                        "trigger": {"refresh_cron": "0 3 * * *"}},
                                       defs["BankTemplateMentalModel"], TEMPLATE_SCHEMA)
        self.assertEqual(model["max_tokens"], 2048)
        self.assertEqual(model["tags"], [])
        self.assertEqual(model["trigger"]["refresh_cron"], "0 3 * * *")
        self.assertIs(model["trigger"]["refresh_after_consolidation"], False)
        self.assertEqual(model["trigger"]["mode"], "full")

    def test_fixture_is_the_pinned_upstream_schema(self):
        try:
            http = importlib.import_module("hindsight_api.api.http")
        except ImportError as e:
            self.skipTest(f"hindsight_api not importable ({e})")
        pinned = next(line.split("=", 1)[1].strip().strip('"') for line in
                      (lifecycle.REPO / "hindsight/hindsight-api-slim/pyproject.toml").read_text().splitlines()
                      if line.startswith("version"))
        if importlib.metadata.version("hindsight-api-slim") != pinned:
            self.skipTest("hindsight_api is not the pinned version")
        self.assertEqual(json.loads(json.dumps(http.BankTemplateManifest.model_json_schema())), TEMPLATE_SCHEMA)



class RenamedKeyTest(unittest.TestCase):
    """v1.3.0 renamed knowledge_page_default_trigger to page_default_trigger; it takes either and exports both,
    the new one winning (engine/bank_templates.py:192-206, 300-307)."""
    TRIGGER = {"refresh_cron": "0 3 * * *"}

    def live(self, trigger):
        return {"bank": {"page_default_trigger": trigger, "knowledge_page_default_trigger": trigger}}

    def test_either_key_in_the_file_is_one_setting(self):
        for key in ("page_default_trigger", "knowledge_page_default_trigger"):
            bank = {"id": "notes", "template": {"bank": {key: self.TRIGGER}}}
            for prune in (False, True):
                with self.subTest(key=key, prune=prune):
                    result = bankfile.plan(bank, self.live(self.TRIGGER), [], TEMPLATE_SCHEMA, prune=prune)
                    self.assertEqual((result.config, result.unmanaged, result.reset_config), ({}, [], False))
                    self.assertEqual([line for line in result.lines if "trigger" in line], [])

    def test_a_changed_trigger_is_one_change_under_the_new_name(self):
        bank = {"id": "notes", "template": {"bank": {"knowledge_page_default_trigger": self.TRIGGER}}}
        result = bankfile.plan(bank, self.live({"refresh_cron": "0 1 * * *"}), [], TEMPLATE_SCHEMA)
        self.assertEqual(result.config, {"page_default_trigger": self.TRIGGER})
        self.assertEqual(len([line for line in result.lines if "trigger" in line]), 1)

    def test_the_new_name_wins_when_both_differ(self):
        bank = {"id": "notes", "template": {"bank": {"page_default_trigger": self.TRIGGER}}}
        live = {"bank": {"page_default_trigger": self.TRIGGER, "knowledge_page_default_trigger": {"refresh_cron": "x"}}}
        self.assertEqual(bankfile.plan(bank, live, [], TEMPLATE_SCHEMA).config, {})
        self.assertEqual(bankfile.canonical_config({"knowledge_page_default_trigger": 1, "page_default_trigger": 2}),
                         {"page_default_trigger": 2})

    def test_the_new_webhook_event_is_accepted(self):
        self.assertIn("mental_model.refreshed", bankfile.WEBHOOK_EVENT_TYPES)

def missing_required(value, schema, root, where="template"):
    """Required properties of upstream's schema the value lacks (as pydantic would refuse them)."""
    problems = []
    for branch in bankfile._branches(schema, root):
        if isinstance(value, dict) and "properties" in branch:
            problems += [f"{where}: {k} is required" for k in branch.get("required", []) if k not in value]
            for key, item in value.items():
                if key in branch["properties"]:
                    problems += missing_required(item, branch["properties"][key], root, f"{where}.{key}")
        elif isinstance(value, list) and "items" in branch:
            for i, item in enumerate(value):
                problems += missing_required(item, branch["items"], root, f"{where}[{i}]")
    return problems


class ExampleTest(unittest.TestCase):
    """The one example banks file the docs and the Console's download point to."""

    def test_the_example_is_a_valid_banks_file_with_a_minimal_and_a_full_entry(self):
        banks = bankfile.load_file(bankfile.EXAMPLE)
        validate_banks(banks)
        minimal, full = banks
        self.assertEqual(set(minimal), {"id", "mission"})
        self.assertEqual(set(full), set(bankfile.ENTRY_KEYS))
        self.assertTrue(full["template"]["mental_models"] and full["template"]["directives"])
        self.assertTrue(all(h.get("secret_key") for h in full["webhooks"]))
        manifest = bankfile.desired_manifest(full)
        self.assertEqual(bankfile.unknown_keys(manifest, TEMPLATE_SCHEMA), [])
        self.assertEqual(missing_required(manifest, TEMPLATE_SCHEMA, TEMPLATE_SCHEMA), [])
        engine = StubEngine()
        self.addCleanup(engine.close)
        self.assertEqual(engine.import_template(full["id"], manifest, dry_run=True)[0], 200)

    def test_an_unknown_key_names_the_key_to_use_and_the_example(self):
        for key, use in (("bank_id", "id"), ("display_name", "name"), ("manifest", "template"),
                         ("description", "purpose")):
            with self.subTest(key=key):
                with self.assertRaises(SynedaraError) as e:
                    validate_banks([{"id": "test-a", key: "x"}])
                self.assertIn(f"unknown key {key!r} (use {use!r}", str(e.exception))
                self.assertIn("docs/examples/banks.json", str(e.exception))
        with self.assertRaises(SynedaraError) as e:
            validate_banks([{"id": "test-a", "colour": "x"}])
        self.assertNotIn("(use ", str(e.exception))
        self.assertIn("docs/examples/banks.json", str(e.exception))

    def test_an_entry_without_an_id_names_the_key_it_has_instead(self):
        with self.assertRaises(SynedaraError) as e:
            validate_banks([{"bank_id": "team-a"}])
        self.assertIn("'bank_id'", str(e.exception))
        self.assertIn("use 'id'", str(e.exception))


class ApplyTest(unittest.TestCase):
    """install and configure against the stub engine with the allowlist on."""

    def setUp(self):
        self.engine = StubEngine()
        self.tmp = runtime_dir()
        self.dir = Path(self.tmp.name)
        no_console(self)
        self.runtime = self.dir / "rt"
        self.runner = FakeRunner(docker_rules())
        patcher = mock.patch.object(lifecycle.preflight, "run", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        pins = mock.patch("synedara_cli.settings.Install.pins", autospec=True,
                          side_effect=lambda self: {**read_env(Path(lifecycle.REPO, "stack/images.env")),
                                                    "SYNEDARA_EMBEDDINGS_MODEL_DIGEST": WEIGHTS})
        pins.start()
        self.addCleanup(pins.stop)
        self.secrets = self.dir / "import.env"
        self.secrets.write_text(f"SYNEDARA_TENANT_API_KEY={TOKEN}\nSYNEDARA_WEBHOOK_SECRET_OPS={HOOK_SECRET}\n")
        self.banks = [
            {"id": "test-a", "name": NAME, "mission": "Notes of team A", "template": TEMPLATE,
             "purpose": "Team A notes", "webhooks": [{"url": "https://hooks.test/a", "event_types": ["retain.completed"],
                           "secret_key": "SYNEDARA_WEBHOOK_SECRET_OPS",
                           "http_config": {"headers": {"X-Token": "header-secret-value"}}}]},
            {"id": "test-b"},
        ]

    def tearDown(self):
        self.engine.close()
        self.tmp.cleanup()

    def banks_file(self, banks=None):
        path = self.dir / "banks-in.json"
        path.write_text(json.dumps(self.banks if banks is None else banks))
        return path

    def cli(self, *argv):
        return run_cli(["--runtime-dir", str(self.runtime), *argv], self.runner)

    def install(self, *extra):
        self.engine.allowed = {b["id"] for b in self.banks}
        return self.cli("install", "--no-schedule", "--set", f"SYNEDARA_LAN_PORT={self.engine.port}",
                        "--banks-file", str(self.banks_file()), "--secrets-file", str(self.secrets), *extra)

    def writes(self):
        """Bank configuration writes (the install verification's store, recall and delete excluded)."""
        return [r for r in self.engine.requests
                if r[0] in ("POST", "PATCH", "PUT") and "dry_run=true" not in r[2]
                and not r[1].endswith(("/memories", "/memories/recall", "/reflect"))]

    def test_install_applies_the_full_configuration(self):
        code, out, err = self.install()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.engine.banks["test-a"]["config"],
                         {**TEMPLATE["bank"], "reflect_mission": "Notes of team A"})
        self.assertEqual(self.engine.directives["test-a"]["Cite sources"],
                         {"name": "Cite sources", "content": "Always name the source.", "priority": 5,
                          "is_active": True, "tags": []})
        hook = self.engine.webhooks["test-a"][0]
        self.assertEqual((hook["url"], hook["event_types"], hook["secret"]),
                         ("https://hooks.test/a", ["retain.completed"], HOOK_SECRET))
        self.assertEqual(hook["http_config"], {"method": "POST", "timeout_seconds": 30,
                                               "headers": {"X-Token": "header-secret-value"}, "params": {}})
        self.assertEqual(self.engine.banks["test-b"]["config"], {})  # created, upstream defaults kept
        self.assertEqual(self.engine.banks["test-a"]["name"], NAME)
        self.assertNotIn("name", self.engine.banks["test-b"])  # no name in the file: the engine's (its id) kept
        self.assertEqual([r[3] for r in self.engine.requests if r[0] == "PATCH" and r[1] == "/v1/default/banks/test-a"],
                         [{"name": NAME}])
        # every manifest was dry-run before the first write
        imports = [r for r in self.engine.requests if r[1].endswith("/import")]
        first_write = next(i for i, r in enumerate(imports) if "dry_run=true" not in r[2])
        self.assertEqual({r[1] for r in imports[:first_write]}, {"/v1/default/banks/test-a/import"})
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime / "banks.json").st_mode), 0o600)
        stored = json.loads((self.runtime / "banks.json").read_text())
        self.assertEqual(stored[0]["template"], TEMPLATE)
        secrets = read_env(self.runtime / "secrets.env")
        self.assertEqual(secrets["SYNEDARA_WEBHOOK_SECRET_OPS"], HOOK_SECRET)
        self.assertEqual(secrets_in(out + err, secrets), [], "a secret was printed")
        self.assertNotIn("header-secret-value", out + err)

    def test_configure_again_writes_nothing(self):
        self.assertEqual(self.install()[0], 0)
        self.engine.requests.clear()
        code, out, err = self.cli("configure")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.writes(), [], "an unchanged banks file must not write")
        self.assertIn("bank test-a: unchanged", out)

    def test_a_live_difference_needs_confirmation_and_only_it_is_written(self):
        self.assertEqual(self.install()[0], 0)
        self.engine.banks["test-a"]["config"]["reflect_mission"] = "edited in the admin UI"
        self.engine.banks["test-a"]["config"]["disposition_empathy"] = 2   # not in the file: left alone
        self.engine.directives["test-a"]["Live only"] = {"name": "Live only", "content": "x", "priority": 0,
                                                         "is_active": True, "tags": []}
        self.engine.requests.clear()
        code, out, err = self.cli("configure")
        self.assertEqual(code, 2, out + err)  # non-interactive, no --accept-bank-diff
        self.assertIn('bank test-a: bank.reflect_mission: file "Notes of team A", live "edited in the admin UI"', out)
        self.assertEqual(self.writes(), [])
        from synedara_cli import core
        result = core.run({"command": ["configure"], "runtime_dir": str(self.runtime)}, runner=self.runner)
        self.assertEqual(result["exit_code"], 2)  # from the Console (code): the Console's words, no CLI flag
        self.assertIn("bank differences not applied", result["error"])
        self.assertNotIn("--", result["error"])
        self.assertEqual(self.writes(), [])
        code, out, err = self.cli("configure", "--accept-bank-diff")
        self.assertEqual(code, 0, err)
        written = [r for r in self.writes() if r[1].endswith("/import")]
        self.assertEqual(written, [("POST", "/v1/default/banks/test-a/import", "",
                                    {"version": "1", "bank": {"reflect_mission": "Notes of team A"}})])
        self.assertEqual(self.engine.banks["test-a"]["config"]["disposition_empathy"], 2)
        self.assertIn("Live only", self.engine.directives["test-a"])
        self.assertIn("directives not in the banks file (kept): Live only", out)
        self.assertIn("config not in the banks file (left as is): disposition_empathy", out)

    def test_invalid_template_is_refused_before_anything_is_saved(self):
        self.assertEqual(self.install()[0], 0)
        saved = (self.runtime / "banks.json").read_text()
        bad = json.loads(json.dumps(self.banks))
        bad[0]["template"] = {**TEMPLATE, "bank": {**TEMPLATE["bank"], "retain_extraction_mode": "loose"}}
        bad.append({"id": "test-c", "template": {"version": "1", "bank": {"retain_mision": "typo"}}})
        self.engine.requests.clear()
        code, out, err = self.cli("configure", "--banks-file", str(self.banks_file(bad)), "--accept-bank-diff")
        self.assertEqual(code, 1)
        self.assertIn("retain_extraction_mode: must be one of", err)
        self.assertIn("bank 'test-c': template.bank: unknown key 'retain_mision'", err)
        self.assertIn("nothing was applied", err)
        self.assertEqual((self.runtime / "banks.json").read_text(), saved)
        self.assertEqual(self.writes(), [])

    def test_mental_models_need_ai_on(self):
        banks = [{"id": "test-a", "template": {"version": "1", "mental_models": [
            {"id": "overview", "name": "Overview", "source_query": "What matters?"}]}}]
        self.banks = banks
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("mental models, which need ai=on", err)
        self.assertNotIn("test-a", self.engine.banks)

    def test_missing_webhook_secret(self):
        self.secrets.write_text(f"SYNEDARA_TENANT_API_KEY={TOKEN}\n")
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("secret SYNEDARA_WEBHOOK_SECRET_OPS is not in the runtime secrets", err)

    def test_webhook_difference_is_patched_by_url(self):
        self.assertEqual(self.install()[0], 0)
        self.engine.webhooks["test-a"][0]["enabled"] = False
        self.engine.requests.clear()
        code, out, err = self.cli("configure", "--accept-bank-diff")
        self.assertEqual(code, 0, err)
        patches = [r for r in self.writes() if r[0] == "PATCH"]
        self.assertEqual(patches, [])  # `enabled` is not in the file: left alone
        self.banks[0]["webhooks"][0]["enabled"] = True
        code, out, err = self.cli("configure", "--banks-file", str(self.banks_file()), "--accept-bank-diff")
        self.assertEqual(code, 0, err)
        patches = [r for r in self.writes() if r[0] == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0][3], {"enabled": True})
        self.assertIs(self.engine.webhooks["test-a"][0]["enabled"], True)
        self.assertEqual(len(self.engine.webhooks["test-a"]), 1)

    def test_a_live_name_difference_needs_confirmation_and_only_the_name_is_written(self):
        self.assertEqual(self.install()[0], 0)
        self.engine.banks["test-a"]["name"] = "renamed in the admin UI"
        self.engine.banks["test-b"]["name"] = "Team B"  # not in the file: left alone, and noted
        self.engine.requests.clear()
        code, out, err = self.cli("configure")
        self.assertEqual(code, 2, out + err)
        self.assertIn(f'bank test-a: name: file "{NAME}", live "renamed in the admin UI"', out)
        self.assertIn('bank test-b: name not in the banks file (left as is): "Team B"', out)
        self.assertEqual(self.writes(), [])
        code, out, err = self.cli("configure", "--preview")
        self.assertEqual(code, 0, err)
        self.assertIn(f'bank test-a: name: file "{NAME}", live "renamed in the admin UI"', out)
        self.assertEqual(self.writes(), [])
        code, out, err = self.cli("configure", "--accept-bank-diff")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.writes(), [("PATCH", "/v1/default/banks/test-a", "", {"name": NAME})])
        self.assertEqual((self.engine.banks["test-a"]["name"], self.engine.banks["test-b"]["name"]), (NAME, "Team B"))
        self.assertIn("bank test-a: updated", out)

    def test_a_name_added_to_the_file_is_written_on_configure(self):
        self.assertEqual(self.install()[0], 0)
        self.banks[1]["name"] = "Team B"
        self.engine.requests.clear()
        code, out, err = self.cli("configure", "--banks-file", str(self.banks_file()), "--accept-bank-diff")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.writes(), [("PATCH", "/v1/default/banks/test-b", "", {"name": "Team B"})])
        self.assertEqual(self.engine.banks["test-b"]["name"], "Team B")

    def test_unlisted_bank_is_refused_by_the_allowlist(self):
        self.assertEqual(self.install()[0], 0)
        from synedara_cli.api import Api
        api = Api(f"http://127.0.0.1:{self.engine.port}", TOKEN)
        with self.assertRaisesRegex(SynedaraError, "HTTP 403"):
            api.import_bank("test-unlisted", {"version": "1"})
        self.assertNotIn("test-unlisted", self.engine.banks)

    def test_export_round_trip_and_redaction(self):
        self.assertEqual(self.install()[0], 0)
        code, out, err = self.cli("bank", "export", "test-a", "test-b")
        self.assertEqual(code, 0, err)
        exported = json.loads(out)
        self.assertEqual([e["id"] for e in exported], ["test-a", "test-b"])
        self.assertEqual(exported[0]["template"]["bank"]["reflect_mission"], "Notes of team A")
        self.assertEqual((exported[0]["name"], "name" in exported[1]), (NAME, False))  # an id-only name is left out
        self.assertEqual(exported[0]["webhooks"][0]["http_config"]["headers"], {"X-Token": "<redacted>"})
        self.assertNotIn("header-secret-value", out + err)
        self.assertIn("secret_key", err)
        target = self.dir / "captured.json"
        code, out, err = self.cli("bank", "export", "test-a", "test-b", "--out", str(target))
        self.assertEqual(code, 0, err)
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        captured = json.loads(target.read_text())
        self.assertEqual(captured[0]["webhooks"][0]["http_config"]["headers"], {"X-Token": "header-secret-value"})
        # a captured file applied to the same banks changes nothing
        validate_banks(captured)
        self.engine.requests.clear()
        code, out, err = self.cli("configure", "--banks-file", str(target))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.writes(), [])

    def test_export_of_a_missing_bank(self):
        self.assertEqual(self.install()[0], 0)
        code, out, err = self.cli("bank", "export", "test-nope")
        self.assertEqual(code, 1)
        self.assertIn("does not exist", err)

    def test_drift_and_accepted_differences(self):
        self.assertEqual(self.install()[0], 0)
        install = Install(self.runtime)
        from synedara_cli.api import Api
        api = Api(f"http://127.0.0.1:{self.engine.port}", TOKEN)
        f = Findings()
        check_bank_drift(install, api, f)
        self.assertFalse(f.failed, f.items)
        self.assertIn(("OK", "live banks match the banks file"), f.items)

        self.engine.banks["test-a"]["config"]["retain_mission"] = "changed"
        f = Findings()
        check_bank_drift(install, api, f)
        line = 'bank test-a: bank.retain_mission: file "Extract decisions.", live "changed"'
        self.assertTrue(f.failed)
        self.assertTrue(any(level == "FAIL" and m.startswith(line) for level, m in f.items), f.items)

        accept = self.dir / "accept.txt"
        accept.write_text("bank test-a: something check does not report\n")
        refused = Findings()
        check_bank_drift(install, api, refused, str(accept))
        self.assertTrue(any(level == "FAIL" and "does not report (nothing accepted)" in m for level, m in refused.items))
        self.assertTrue(any(m.startswith(line) for _, m in refused.items))  # still reported as it is
        self.assertFalse(install.accepted_bank_diff_file.exists())  # nothing accepted
        accept.write_text(line + "\n")
        check_bank_drift(install, api, Findings(), str(accept))
        f = Findings()
        check_bank_drift(install, api, f)  # persisted: later checks accept it too
        self.assertFalse(f.failed, f.items)
        self.assertIn(("INFO", f"{line} (accepted)"), f.items)
        self.assertEqual(stat.S_IMODE(os.stat(install.accepted_bank_diff_file).st_mode), 0o600)

        # configure applies the file, which is the truth again: acceptances are cleared
        self.assertEqual(self.cli("configure", "--accept-bank-diff")[0], 0)
        self.assertFalse(install.accepted_bank_diff_file.exists())
        f = Findings()
        check_bank_drift(install, api, f)
        self.assertFalse(f.failed, f.items)

    def test_refused_install_saves_no_banks_file(self):
        self.banks[0]["template"] = {**TEMPLATE, "bank": {**TEMPLATE["bank"], "retain_extraction_mode": "loose"}}
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("nothing was applied", err)
        self.assertFalse((self.runtime / "banks.json").exists(), "a refused banks file must not be saved")
        self.assertEqual(self.writes(), [])

    def test_private_webhook_destination_is_refused_before_anything_is_written(self):
        self.banks[0]["webhooks"][0]["url"] = "http://10.0.0.5/hook"
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("private/loopback/link-local", err)
        self.assertIn("HINDSIGHT_API_WEBHOOK_ALLOWED_HOSTS", err)
        self.assertEqual(self.writes(), [])
        self.assertNotIn("test-a", self.engine.banks)
        # the engine's own allowlist setting permits it, as upstream does
        code, out, err = self.cli("install", "--reinstall", "--no-schedule", "--banks-file", str(self.banks_file()),
                                  "--engine-setting", "HINDSIGHT_API_WEBHOOK_ALLOWED_HOSTS=10.0.0.5")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.engine.webhooks["test-a"][0]["url"], "http://10.0.0.5/hook")

    def test_configure_takes_the_webhook_allowlist_from_its_engine_settings(self):
        self.assertEqual(self.install()[0], 0)
        self.banks[0]["webhooks"].append({"url": "http://10.0.0.7/hook"})
        code, out, err = self.cli("configure", "--banks-file", str(self.banks_file()), "--accept-bank-diff")
        self.assertEqual(code, 1)
        self.assertIn("HINDSIGHT_API_WEBHOOK_ALLOWED_HOSTS", err)
        code, out, err = self.cli("configure", "--banks-file", str(self.banks_file()), "--accept-bank-diff",
                                  "--engine-setting", "HINDSIGHT_API_WEBHOOK_ALLOWED_HOSTS=10.0.0.7")
        self.assertEqual(code, 0, err)
        self.assertIn("http://10.0.0.7/hook", [h["url"] for h in self.engine.webhooks["test-a"]])

    def test_configure_with_the_engine_stopped_validates_before_saving(self):
        self.assertEqual(self.install()[0], 0)
        saved = {name: (self.runtime / name).read_text() for name in ("banks.json", "settings.env")}
        self.engine.down = True
        starts = []

        def start(args, kwargs):
            starts.append(kwargs.get("env") or {})
            self.engine.down = False
            return result()
        self.runner.on(lambda a: a[:2] == ["docker", "compose"] and "up" in a, start)
        bad = json.loads(json.dumps(self.banks))
        bad[0]["template"] = {**TEMPLATE, "bank": {**TEMPLATE["bank"], "retain_extraction_mode": "loose"}}
        bad.append({"id": "test-c"})
        self.engine.requests.clear()
        code, out, err = self.cli("configure", "--banks-file", str(self.banks_file(bad)), "--accept-bank-diff")
        self.assertEqual(code, 1, out + err)
        self.assertIn("retain_extraction_mode: must be one of", err)
        self.assertEqual(len(starts), 1, "the stopped engine is started once, with the current configuration")
        # on the image it ran before: only `upgrade` moves the engine to another image
        self.assertEqual(starts[0].get("SYNEDARA_ENGINE_IMAGE_OVERRIDE"), "img")
        self.assertEqual({name: (self.runtime / name).read_text() for name in saved}, saved)
        self.assertEqual(self.writes(), [])

    def test_printed_lines_never_show_a_webhook_url(self):
        secret_path = "services/T0/B0/url-secret-value"
        self.banks[0]["webhooks"][0]["url"] = f"https://hooks.test/{secret_path}"
        code, out, err = self.install()
        self.assertEqual(code, 0, err)
        self.engine.webhooks["test-a"].append({"id": "00000000-0000-0000-0000-000000000009", "bank_id": "test-a",
                                               "url": "https://other.test/live-only-secret", "event_types": [],
                                               "enabled": True, "http_config": {}})
        self.banks[0]["webhooks"][0]["enabled"] = False
        code, out2, err2 = self.cli("configure", "--banks-file", str(self.banks_file()), "--accept-bank-diff")
        self.assertEqual(code, 0, err2)
        f = Findings()
        from synedara_cli.api import Api
        self.engine.webhooks["test-a"][0]["enabled"] = True
        check_bank_drift(Install(self.runtime), Api(f"http://127.0.0.1:{self.engine.port}", TOKEN), f)
        code, out3, err3 = self.cli("bank", "export", "test-a")
        printed = out + err + out2 + err2 + "\n".join(m for _, m in f.items) + out3 + err3
        self.assertIn("https://hooks.test/<redacted:", out2)
        self.assertNotIn(secret_path, printed)
        self.assertNotIn("live-only-secret", printed)
        self.assertTrue(any("webhook https://hooks.test/<redacted:" in m for _, m in f.items), f.items)

    def test_a_printed_export_is_refused_as_a_banks_file(self):
        self.assertEqual(self.install()[0], 0)
        code, out, err = self.cli("bank", "export", "test-a", "test-b")
        self.assertEqual(code, 0, err)
        printed = self.dir / "printed.json"
        printed.write_text(out)
        self.engine.requests.clear()
        code, out, err = self.cli("configure", "--banks-file", str(printed), "--accept-bank-diff")
        self.assertEqual(code, 1)
        self.assertIn("masked value", err)
        self.assertIn("--out", err)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.engine.webhooks["test-a"][0]["http_config"]["headers"],
                         {"X-Token": "header-secret-value"})

    def test_export_without_an_install(self):
        code, out, err = run_cli(["--runtime-dir", str(self.dir / "none"), "bank", "export", "test-a"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("no install at", err)
        # from another instance, with its token, no install is needed
        self.engine.banks["test-a"] = {"config": {"retain_mission": "m"}}
        with mock.patch.dict(os.environ, {"SYNEDARA_API_TOKEN": TOKEN}):
            code, out, err = run_cli(["--runtime-dir", str(self.dir / "none"), "bank", "export", "test-a",
                                      "--url", f"http://127.0.0.1:{self.engine.port}"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)[0]["template"]["bank"], {"retain_mission": "m"})

    def test_a_name_difference_is_drift(self):
        self.assertEqual(self.install()[0], 0)
        self.engine.banks["test-a"]["name"] = "renamed"
        from synedara_cli.api import Api
        f = Findings()
        check_bank_drift(Install(self.runtime), Api(f"http://127.0.0.1:{self.engine.port}", TOKEN), f)
        self.assertTrue(any(level == "FAIL" and m.startswith(f'bank test-a: name: file "{NAME}", live "renamed"')
                            for level, m in f.items), f.items)

    def test_missing_bank_is_drift(self):
        self.assertEqual(self.install()[0], 0)
        del self.engine.banks["test-b"]
        from synedara_cli.api import Api
        f = Findings()
        check_bank_drift(Install(self.runtime), Api(f"http://127.0.0.1:{self.engine.port}", TOKEN), f)
        self.assertTrue(any(level == "FAIL" and "bank test-b: does not exist yet" in m for level, m in f.items))


class ApiErrorTest(unittest.TestCase):
    def test_http_errors_are_closed(self):
        """A refused request must not leave its response open (ResourceWarning on every error path)."""
        import gc
        import warnings
        from synedara_cli.api import Api
        engine = StubEngine()
        self.addCleanup(engine.close)
        api = Api(f"http://127.0.0.1:{engine.port}", "wrong-token")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with self.assertRaisesRegex(SynedaraError, "HTTP 401"):
                api.list_banks()
            gc.collect()
        self.assertEqual([str(w.message) for w in caught if issubclass(w.category, ResourceWarning)], [])


if __name__ == "__main__":
    unittest.main()
