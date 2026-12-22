"""The Advanced settings page (guide Phase 7.12): every setting no other page covers with its default, current
value and explanation; engine pass-through settings set, changed and removed (credentials write-only); checked
as configure checks them; the services that restart stated before anything is applied."""
import html
import os
import re
import stat
from pathlib import Path
from unittest import mock

from synedara_cli.util import read_env, write_env
from synedara_console import settings_page

from .test_console import ConsoleHarness


class SettingsPageTest(ConsoleHarness):
    def setUp(self):
        super().setUp()
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_CONSOLE_PORT": str(self.port),
                                                  "SYNEDARA_ENGINE_CPUS": "2"})
        write_env(self.runtime / "engine.env", {"HINDSIGHT_API_RETAIN_CHUNK_SIZE": "4000",
                                                "HINDSIGHT_API_RERANKER_TEI_API_KEY": "tei-secret-value"})
        self.started = []
        patcher = mock.patch.object(settings_page.jobs, "start", side_effect=self.record)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_up_account()

    def record(self, install, request, user, cleanup=()):
        entry = {"request": request, "cleanup": [str(c) for c in cleanup]}
        if request["options"].get("engine_env"):
            path = request["options"]["engine_env"]
            entry["engine_env"] = read_env(path)
            entry["mode"] = stat.S_IMODE(os.stat(path).st_mode)
        self.started.append(entry)
        return f"{len(self.started):032x}"

    def fields(self, page):
        found = dict(re.findall(r'<input type="text" id="(SYNEDARA_[A-Z0-9_]+)" name="[^"]+" value="([^"]*)"', page))
        found.update(re.findall(r'<select id="(SYNEDARA_[A-Z0-9_]+)" name="[^"]+"[^>]*>.*?<option value="([^"]*)" '
                                r'selected>', page))
        return {k: html.unescape(v) for k, v in found.items()}

    def save(self, changes):
        status, _, page = self.request("/settings")
        return self.request("/settings", {"csrf": self.csrf(page), **self.fields(page), **changes})

    def test_the_page(self):
        status, _, page = self.request("/settings")
        self.assertEqual(status, 200)
        for group in ("Listeners", "The Synedara Console", "Resources", "Health checks", "Engine", "Clients",
                      "Preflight minimums", "Alerts", "Engine settings"):
            self.assertIn(f">{group}<", page)
        defaults = read_env(settings_page.STACK / "defaults.env")
        for key in settings_page.KEYS:
            self.assertIn(f'id="{key}"', page, key)
            self.assertTrue(settings_page.explanations().get(key), f"{key} has no explanation in docs/settings.md")
        self.assertIn("default 3", page)  # SYNEDARA_ENGINE_CPUS, set to 2 here
        self.assertIn(html.escape(settings_page.explanations()["SYNEDARA_ENGINE_WORKER_ID"]), page)
        for key in ("SYNEDARA_LAN_URL", "SYNEDARA_REALM"):  # on no other page to change
            self.assertIn(f'id="{key}"', page)
        self.assertIn("default: the first bank", page)  # SYNEDARA_CLIENT_DEFAULT_BANK
        self.assertEqual(self.fields(page)["SYNEDARA_ENGINE_CPUS"], "2")
        self.assertIn("HINDSIGHT_API_RETAIN_CHUNK_SIZE", page)
        self.assertIn("4000", page)
        self.assertNotIn("tei-secret-value", page)  # a credential shows only "set"
        self.assertIn('href="/settings"', page)
        self.assertTrue(defaults)
        for key in ("SYNEDARA_ENGINE_THREADS", "SYNEDARA_RERANKER_CANDIDATES_LOW", "SYNEDARA_RERANKER_BUCKET_BATCHING",
                    "SYNEDARA_REFLECT_MAX_ITERATIONS", "SYNEDARA_REFLECT_WALL_TIMEOUT", "SYNEDARA_CLIENT_AUTO_INJECT"):
            self.assertIn(f'id="{key}"', page, key)

    def test_values_are_checked_at_their_fields(self):
        for changes, field, text in (({"SYNEDARA_ENGINE_MEMORY": "lots"}, "SYNEDARA_ENGINE_MEMORY", "with a unit"),
                                     ({"SYNEDARA_LAN_BIND": "memory.lan"}, "SYNEDARA_LAN_BIND", "IP address"),
                                     ({"engine_add": "OTHER_THING=1"}, "engine_add", "HINDSIGHT_API_"),
                                     ({"engine_add": "HINDSIGHT_API_LLM_MODEL=x"}, "engine_add", "AI and models"),
                                     ({"engine_add": "HINDSIGHT_API_REFLECT_WALL_TIMEOUT=60"}, "engine_add",
                                      "SYNEDARA_REFLECT_WALL_TIMEOUT"),
                                     ({"engine_add": "HINDSIGHT_API_COHERE_API_KEY=x"}, "engine_add", "credential"),
                                     ({"engine_add": "no equals sign"}, "engine_add", "KEY=VALUE"),
                                     ({"engine_add": "HINDSIGHT_API_A B=1"}, "engine_add", "letters, digits"),
                                     ({"engine_add": "HINDSIGHT_API_RETAIN_CHUNK_SIZE=5000",
                                       "unset-HINDSIGHT_API_RETAIN_CHUNK_SIZE": "yes"}, "engine_add", "both"),
                                     ({"credential_name": "HINDSIGHT_API_OTEL_ENDPOINT", "credential_value": "x"},
                                      "credential_name", "not a credential"),
                                     ({"SYNEDARA_ENROLL_PORT": str(self.port)}, "SYNEDARA_ENROLL_PORT",
                                      "same port")):
            with self.subTest(text):
                status, _, page = self.save(changes)
                self.assertEqual(status, 400, page)
                self.assertIn(f'id="{field}-error"', page)
                self.assertIn(text, page)
        status, _, page = self.save({})
        self.assertEqual(status, 400)
        self.assertIn("Nothing changed", page)
        self.assertIn('href="#settings-form"', page)
        self.assertIn('id="settings-form"', page)
        self.assertEqual(self.started, [])

    def test_a_change_is_confirmed_with_the_services_that_restart(self):
        status, _, page = self.save({"SYNEDARA_ENGINE_MEMORY": "6g", "SYNEDARA_GATEWAY_HEALTH_RETRIES": "5",
                                     "SYNEDARA_MIN_DISK_GB_LOCAL": "30", "unset-HINDSIGHT_API_RETAIN_CHUNK_SIZE": "yes",
                                     "engine_add": "HINDSIGHT_API_RETAIN_MAX_TOKENS=8000",
                                     "credential_name": "HINDSIGHT_API_RERANKER_TEI_API_KEY",
                                     "credential_value": "a-new-tei-secret"})
        self.assertEqual(status, 200, page)
        for text in ("SYNEDARA_ENGINE_MEMORY: 4g -&gt; 6g", "HINDSIGHT_API_RETAIN_CHUNK_SIZE: removed",
                     "HINDSIGHT_API_RERANKER_TEI_API_KEY: set (not shown)", "Restarts: engine, gateway"):
            self.assertIn(text, page)
        self.assertNotIn("a-new-tei-secret", page)  # never echoed back, not even hidden
        self.assertEqual(self.started, [])
        pending = re.search(r'name="pending" value="([0-9a-f]+)"', page).group(1)
        status, _, _ = self.request("/settings/apply", {"csrf": self.csrf(page), "pending": pending})
        self.assertEqual(status, 303)
        started = self.started[-1]
        options = started["request"]["options"]
        self.assertEqual(sorted(options["set"]), ["SYNEDARA_ENGINE_MEMORY=6g", "SYNEDARA_GATEWAY_HEALTH_RETRIES=5",
                                                  "SYNEDARA_MIN_DISK_GB_LOCAL=30"])
        self.assertEqual(options["unset_engine_setting"], ["HINDSIGHT_API_RETAIN_CHUNK_SIZE"])
        self.assertTrue(options["leave_bank_diff"])
        self.assertEqual(started["engine_env"], {"HINDSIGHT_API_RETAIN_MAX_TOKENS": "8000",
                                                 "HINDSIGHT_API_RERANKER_TEI_API_KEY": "a-new-tei-secret"})
        self.assertEqual(started["mode"], 0o600)
        self.assertEqual(started["cleanup"], [str(Path(options["engine_env"]).parent)])
        status, _, _ = self.request("/settings/apply", {"csrf": self.csrf(page), "pending": pending})
        self.assertEqual(status, 400)  # one confirmation, one apply
        status, _, page = self.save({"SYNEDARA_ENGINE_MEMORY": "5g"})
        pending = re.search(r'name="pending" value="([0-9a-f]+)"', page).group(1)
        plan = self.runtime / "console" / f"settings-input-{pending}" / "plan.json"
        import json
        import time
        plan.write_text(json.dumps({**json.loads(plan.read_text()), "created": time.time() - 7200}))
        status, _, _ = self.request("/settings/apply", {"csrf": self.csrf(page), "pending": pending})
        self.assertEqual(status, 400)  # older than an hour, whatever the sweep did

    def test_what_restarts(self):
        for keys, access, expected in (
                (["SYNEDARA_LAN_PORT"], "local", "gateway"), (["SYNEDARA_CONSOLE_PORT"], "local", "the Synedara Console"),
                (["SYNEDARA_MIN_RAM_MB_LOCAL", "SYNEDARA_CLIENT_DEFAULT_BANK"], "local", "nothing"),
                (["SYNEDARA_ENGINE_IMAGE_OVERRIDE"], "local", "nothing; the image override is used at the next upgrade"),
                (["SYNEDARA_ENGINE_IMAGE_OVERRIDE", "SYNEDARA_ENGINE_CPUS"], "local",
                 "engine; the image override is used at the next upgrade"),
                (["SYNEDARA_AUTH_MEMORY"], "online", "auth"), (["SYNEDARA_AUTH_MEMORY"], "local", "nothing"),
                (["SYNEDARA_PUBLIC_PORT"], "local", "nothing"), (["SYNEDARA_PUBLIC_PORT"], "online", "gateway"),
                (["SYNEDARA_RERANKER_PROVIDER"], "local", "engine")):
            self.assertEqual(settings_page.restarts(keys, False, access), expected, (keys, access))
        self.assertEqual(settings_page.restarts([], True, "local"), "engine")
