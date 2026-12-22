"""The AI and models page (guide Phase 7.4): the current setup with credentials as set/not set and the last test,
a grouped provider choice, every LLM with its own fields and a model list fetched from the provider (SYN-49),
a preview of every change, apply as a configure job, and a test whose progress shows on the page."""
import json
import os
import re
import stat
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli.util import read_env, write_env
from synedara_console import ai_page, engine_facts, jobs, llm_entries

from .test_console import ConsoleHarness
from .test_models import KEY as PROVIDER_KEY, FakeProvider

PROVIDERS = [{"name": "openai", "requires_key": True, "default_model": "gpt-4o-mini"},
             {"name": "anthropic", "requires_key": True, "default_model": "claude-haiku-4-5"},
             {"name": "ollama", "requires_key": False, "default_model": "gemma3:12b"},
             {"name": "openai-codex", "requires_key": False, "default_model": "gpt-5"},
             {"name": "chatgpt", "requires_key": False, "default_model": "gpt-5"},
             {"name": "mock", "requires_key": False, "default_model": "mock"}]
OLLAMA = "http://192.0.2.5:11434/v1"
AUTH = json.dumps({"tokens": {"access_token": "a", "refresh_token": "r"}})
KEY = "a-stored-credential-value"


class AiHarness(ConsoleHarness):
    def setUp(self):
        super().setUp()
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_AI": "on", "SYNEDARA_LLM_PROVIDER": "openai"})
        write_env(self.runtime / "engine-llm.env", {
            "HINDSIGHT_API_LLM_MODEL": "gpt-4o-mini", "HINDSIGHT_API_LLM_API_KEY": KEY,
            "HINDSIGHT_API_LLM_STRATEGY": '{"mode":"failover"}',
            "HINDSIGHT_API_LLM_1_PROVIDER": "ollama", "HINDSIGHT_API_LLM_1_MODEL": "gemma3:12b",
            "HINDSIGHT_API_LLM_1_BASE_URL": OLLAMA,
            "HINDSIGHT_API_VLM_PROVIDER": "openai", "HINDSIGHT_API_VLM_MODEL": "gpt-4o"})
        patcher = mock.patch.object(engine_facts, "provider_list", return_value=PROVIDERS)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.started = []
        self.cleanups = []
        patcher = mock.patch.object(ai_page.jobs, "start", side_effect=lambda install, request, user, cleanup=():
                                    (self.started.append(request), self.cleanups.append(list(cleanup)), "a" * 32)[2])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_up_account()

    def form(self, **fields):
        status, _, html = self.request("/ai")
        values = {"csrf": self.csrf(html), "ai": "on", "provider": "openai", "model": "gpt-4o-mini", "api_key": "",
                  "codex_auth": "", "entries": "default-1,vision", "new": "",
                  "default-1-provider": "ollama", "default-1-model": "gemma3:12b", "default-1-base_url": OLLAMA,
                  "vision-provider": "openai", "vision-model": "gpt-4o",
                  "extra": "HINDSIGHT_API_LLM_STRATEGY={\"mode\":\"failover\"}"}
        return self.request("/ai", {**values, **fields})

    def pending_of(self, html):
        return re.search(r'name="pending" value="([^"]+)"', html).group(1)


class AiPageTest(AiHarness):
    def test_the_configured_llms_are_shown_without_credentials(self):
        status, _, html = self.request("/ai")
        self.assertEqual(status, 200)
        self.assertNotIn(KEY, html)
        for text in ("primary", "member 1", "vision", "gemma3:12b", "gpt-4o", "not set"):
            self.assertIn(text, html)
        row = re.search(r"<tr>(?:(?!</tr>).)*primary(?:(?!</tr>).)*</tr>", html, re.S).group(0)
        self.assertIn(">set<", row)

    def test_the_last_verification_is_shown_per_llm(self):
        (self.runtime / "llm-verification.json").write_text(json.dumps({"time": "2026-10-30T10:00:00+00:00", "rows": [
            {"slot": "default", "role": "primary", "provider": "openai", "model": "gpt-4o-mini", "status": "ok",
             "error": ""},
            {"slot": "default", "role": "member 1", "provider": "ollama", "model": "gemma3:12b", "status": "failed",
             "error": "ConnectionError: connection refused"}]}))
        html = self.request("/ai")[2]
        self.assertIn("connection refused", html)
        self.assertIn("2026-10-30T10:00:00+00:00", html)

    def test_required_fields_per_provider(self):
        cases = [({"model": ""}, "model", "gpt-4o-mini"),
                 ({"provider": "no-such"}, "provider", "not offered"),
                 ({"provider": "openai-codex", "model": "gpt-5"}, "codex_auth", "Codex login")]
        for fields, field, message in cases:
            status, _, html = self.form(**fields)
            self.assertEqual(status, 400, fields)
            self.assertIn(f'id="{field}-error"', html, fields)
            self.assertIn(message, html, fields)
        write_env(self.runtime / "engine-llm.env", {"HINDSIGHT_API_LLM_MODEL": "gpt-4o-mini"})
        status, _, html = self.form()
        self.assertEqual(status, 400)
        self.assertIn('id="api_key-error"', html)

    def test_preview_lists_changes_and_apply_runs_configure(self):
        status, _, html = self.form(api_key="a-new-credential-value", entries="vision", extra="",
                                    **{"vision-model": "gpt-4.1"})
        self.assertEqual(status, 200, html)
        self.assertNotIn("a-new-credential-value", html)
        for line in ("HINDSIGHT_API_LLM_API_KEY: changed", "HINDSIGHT_API_LLM_1_PROVIDER: removed",
                     "HINDSIGHT_API_LLM_1_MODEL: removed", "HINDSIGHT_API_LLM_1_BASE_URL: removed",
                     "HINDSIGHT_API_VLM_MODEL: gpt-4o -&gt; gpt-4.1"):
            self.assertIn(line, html)
        self.assertNotIn(KEY, html)
        pending = self.runtime / "console" / "ai-pending.json"
        self.assertEqual(stat.S_IMODE(os.stat(pending).st_mode), 0o600)
        self.assertEqual(self.started, [])  # nothing runs before Apply
        pending_id = re.search(r'name="pending" value="([^"]+)"', html).group(1)
        status, headers, _ = self.request("/ai/apply", {"csrf": self.csrf(html), "pending": pending_id})
        self.assertEqual((status, headers["Location"]), (303, "/jobs/" + "a" * 32))
        request = self.started[-1]
        self.assertEqual(request["command"], ["configure"])
        options = request["options"]
        self.assertNotIn("discard_inputs", options)
        self.assertTrue(options["leave_bank_diff"])  # a bank edited in the admin UI never blocks a model change
        self.assertIn("SYNEDARA_LLM_PROVIDER=openai", options["set"])
        self.assertEqual(sorted(options["unset_llm_setting"]),
                         ["HINDSIGHT_API_LLM_1_BASE_URL", "HINDSIGHT_API_LLM_1_MODEL", "HINDSIGHT_API_LLM_1_PROVIDER",
                          "HINDSIGHT_API_LLM_STRATEGY"])
        env = Path(options["llm_env"])
        self.assertEqual(stat.S_IMODE(os.stat(env).st_mode), 0o600)
        self.assertEqual([Path(p) for p in self.cleanups[-1]], [env.parent])  # inputs deleted when the job ends
        self.assertEqual(read_env(env)["HINDSIGHT_API_LLM_API_KEY"], "a-new-credential-value")
        self.assertEqual(read_env(env)["HINDSIGHT_API_VLM_MODEL"], "gpt-4.1")
        self.assertFalse(pending.exists())

    def test_an_unchanged_form_has_nothing_to_apply(self):
        status, _, html = self.form()
        self.assertEqual(status, 200)
        self.assertIn("No changes", html)

    def test_only_the_current_preview_can_be_applied(self):
        status, _, first = self.form(model="gpt-4.1")
        status, _, second = self.form(model="gpt-4.1-mini")
        status, _, html = self.request("/ai/apply", {"csrf": self.csrf(first), "pending": self.pending_of(first)})
        self.assertEqual(status, 400)
        self.assertIn("no longer the current one", html)
        self.assertEqual(self.started, [])
        status, _, _ = self.request("/ai/cancel", {"csrf": self.csrf(second)})
        self.assertEqual(status, 303)
        self.assertFalse((self.runtime / "console" / "ai-pending.json").exists())  # cancelled: no credential kept

    def test_with_ai_off_llm_settings_are_not_changed(self):
        status, _, html = self.form(ai="off", api_key="a-key-typed-while-off")
        self.assertEqual(status, 400)
        self.assertIn("Turn AI on to change them", html)

    def test_members_are_checked_at_their_own_fields(self):
        cases = [({"default-1-provider": "no-such"}, "default-1-provider", "not offered"),
                 ({"default-1-provider": "openai", "default-1-model": "gpt-4o"}, "default-1-api_key",
                  "needs a credential"),
                 ({"default-1-base_url": ""}, "default-1-base_url", "needs its base URL"),
                 ({"extra": "HINDSIGHT_API_LLM_2_PROVIDER=ollama"}, "extra", "set on their own")]
        for fields, field, message in cases:
            status, _, html = self.form(**fields)
            self.assertEqual(status, 400, fields)
            self.assertIn(f'id="{field}-error"', html, fields)
            self.assertIn(message, html, fields)

    def test_operation_chains_are_listed_with_their_members(self):
        llm = read_env(self.runtime / "engine-llm.env")
        write_env(self.runtime / "engine-llm.env", {**llm, "HINDSIGHT_API_RETAIN_LLM_PROVIDER": "ollama",
                                                    "HINDSIGHT_API_RETAIN_LLM_MODEL": "small",
                                                    "HINDSIGHT_API_RETAIN_LLM_1_PROVIDER": "ollama",
                                                    "HINDSIGHT_API_RETAIN_LLM_1_MODEL": "smaller"})
        html = self.request("/ai")[2]
        self.assertIn("smaller", html)
        self.assertIn('id="retain-1-model"', html)  # its own fields, prefilled
        status, _, html = self.form(**{"entries": "default-1,retain,retain-1,vision", "retain-provider": "ollama",
                                       "retain-model": "small", "retain-base_url": OLLAMA,
                                       "retain-1-provider": "ollama", "retain-1-model": "smaller",
                                       "retain-1-base_url": OLLAMA})
        self.assertEqual(status, 200, html)
        self.assertIn("HINDSIGHT_API_RETAIN_LLM_STRATEGY: added", html)  # §1: a chain with members needs it

    def test_a_result_for_another_model_is_not_shown_as_current(self):
        (self.runtime / "llm-verification.json").write_text(json.dumps({"time": "t", "rows": [
            {"slot": "default", "role": "primary", "provider": "openai", "model": "an-older-model", "status": "ok",
             "error": ""}]}))
        self.assertIn("not verified since the last change", self.request("/ai")[2])

    def test_the_provider_list_follows_the_engine_image(self):
        mock.patch.stopall()
        (self.runtime / "console" / "providers.json").write_text(json.dumps({"image": "an-older-image",
                                                                            "providers": PROVIDERS}))
        self.assertIsNone(engine_facts.provider_list(self.install))  # read again for the image that runs now
        self.assertIn("/ai/providers", self.request("/ai")[2])

    def test_the_test_runs_the_in_engine_verification_and_shows_on_this_page(self):
        status, _, html = self.request("/ai")
        status, headers, _ = self.request("/ai/test", {"csrf": self.csrf(html)})
        self.assertEqual((status, headers["Location"]), (303, "/ai"))  # never the generic job page
        self.assertEqual(self.started[-1]["command"], ["llm", "verify"])
        running = {"id": "a" * 32, "status": "running", "started": "now", "count": 1, "result": None,
                   "events": [{"event": "line", "text": "verifying 2 LLMs"}]}
        with mock.patch.object(jobs, "status", return_value=running):
            html = self.request("/ai")[2]
        self.assertIn('data-job="' + "a" * 32 + '"', html)  # console.js polls it, then reloads
        self.assertIn("verifying 2 LLMs", html)
        failed = {**running, "status": "failed", "result": {"error": "the engine is not running"}}
        with mock.patch.object(jobs, "status", return_value=failed):
            html = self.request("/ai")[2]
        self.assertIn("Test every LLM: failed: the engine is not running", html)

    def test_loading_the_provider_list_returns_to_this_page(self):
        status, _, html = self.request("/ai")
        with mock.patch.object(engine_facts, "load_providers", return_value="b" * 32) as load:
            status, headers, _ = self.request("/ai/providers", {"csrf": self.csrf(html)})
        self.assertEqual((status, headers["Location"]), (303, "/ai"))
        load.assert_called_once()


class AiFormTest(AiHarness):
    """The form itself (SYN-49): grouped providers, current setup, every LLM with its own fields, models fetched
    from the provider on the server."""

    def test_current_setup_and_a_grouped_provider_choice(self):
        html = self.request("/ai")[2]
        self.assertIn("Current setup", html)
        self.assertIn("AI is <strong>on</strong>", html)
        self.assertIn('label="API key:', html)
        self.assertIn('label="Model on your own machine:', html)
        self.assertNotIn('<option value="mock"', html)
        self.assertNotIn('<option value="chatgpt"', html)
        self.assertIn("Not offered, because the Console cannot set up their sign-in", html)
        self.assertIn('id="default-1-base_url"', html)
        self.assertIn(f'value="{OLLAMA}"', html)  # prefilled
        self.assertIn("set: leave empty to keep it", html)
        self.assertNotIn(KEY, html)

    def fetch(self, entry="", **fields):
        status, _, html = self.request("/ai")
        values = {"csrf": self.csrf(html), "ai": "on", "provider": "openai", "model": "gpt-4o-mini",
                  "base_url": self.fake.base + "/v1", "api_key": PROVIDER_KEY, "entries": "", "new": "", "extra": "",
                  "action": f"fetch:{entry}"}
        return self.request("/ai", {**values, **fields})

    def start_fake(self):
        self.fake = FakeProvider()
        self.addCleanup(self.fake.close)
        patcher = mock.patch.object(llm_entries, "loopback", return_value=False)  # the fake answers on 127.0.0.1
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_fetch_models_lists_them_on_this_page_and_keeps_the_key_on_the_server(self):
        self.start_fake()
        with self.assertLogs(f"synedara.console.{self.runtime}", "INFO") as logs:
            status, _, html = self.fetch()
        self.assertEqual(status, 200, html)
        self.assertIn('<select id="model" name="model"', html)
        self.assertIn('<option value="gpt-a">gpt-a</option>', html)
        self.assertNotIn(PROVIDER_KEY, html)
        self.assertNotIn(PROVIDER_KEY, "\n".join(logs.output))
        self.assertIn("typed: kept on the server until you apply", html)
        draft = self.runtime / "console" / "ai-draft.json"
        self.assertEqual(stat.S_IMODE(os.stat(draft).st_mode), 0o600)
        status, _, html = self.form(model="gpt-a", api_key="", entries="", base_url=self.fake.base + "/v1", extra="")
        self.assertEqual(status, 200, html)  # the key typed for the fetch is used, not shown
        self.assertIn("HINDSIGHT_API_LLM_API_KEY: changed", html)
        status, _, html = self.form(model="gpt-c", api_key="", entries="", base_url=self.fake.base + "/v1", extra="")
        self.assertEqual(status, 400)
        self.assertIn("is not among the models openai listed", html)
        self.assertRegex(html, r"closest: [^;]*gpt-a")
        self.request("/ai/cancel", {"csrf": self.csrf(html)})
        self.assertFalse(draft.exists())

    def test_an_unchanged_form_keeps_an_llm_that_holds_only_a_key(self):
        llm = read_env(self.runtime / "engine-llm.env")
        write_env(self.runtime / "engine-llm.env", {**llm, "HINDSIGHT_API_RETAIN_LLM_API_KEY": "sk-retain-only"})
        html = self.request("/ai")[2]
        self.assertIn('id="retain-provider"', html)
        self.assertNotIn("sk-retain-only", html)
        prefilled = json.dumps(ai_page.form_values(self.install))
        self.assertNotIn("sk-retain-only", prefilled)  # no stored credential in the form's values at all
        self.assertNotIn(KEY, prefilled)
        status, _, html = self.form(entries="default-1,retain,vision", **{"retain-provider": "", "retain-model": ""})
        self.assertIn("No changes", html)
        status, _, html = self.form(ai="off", entries="default-1,retain,vision",
                                    **{"retain-provider": "", "retain-model": ""})
        self.assertNotIn("Turn AI on to change them", html)  # off, nothing else changed

    def test_with_ai_off_a_base_url_not_sent_is_unchanged(self):
        fields = {"ai": "off", "extra": '{"mode":"failover"}'.join(("HINDSIGHT_API_LLM_STRATEGY=", ""))}
        status, _, html = self.form(**fields)
        self.assertNotIn("Turn AI on", html)
        status, _, html = self.form(**{**fields, "default-1-base_url": "http://192.0.2.9:11434/v1"})
        self.assertIn("Turn AI on to change them", html)
        html = self.request("/ai", {"csrf": self.csrf(html), "ai": "off", "provider": "openai", "model": "gpt-4o-mini",
                                    "entries": "default-1,vision", "default-1-provider": "ollama",
                                    "default-1-model": "gemma3:12b", "vision-provider": "openai",
                                    "vision-model": "gpt-4o", "extra": fields["extra"]})[2]
        self.assertNotIn("Turn AI on", html)  # the hidden (disabled) field was not sent

    def test_a_changed_list_of_llms_shows_the_stored_setup_again(self):
        status, _, html = self.form(action="add", entries="vision,nothing-like-this")
        self.assertEqual(status, 400)
        self.assertIn("is not an LLM of this form", html)
        self.assertIn('id="default-1-provider"', html)  # the stored setup, not a broken page
        status, _, html = self.form(entries="vision,nothing-like-this")
        self.assertEqual(status, 400)
        self.assertIn("is not an LLM of this form", html)

    def test_a_refused_key_shows_at_the_model_field(self):
        self.start_fake()
        status, _, html = self.fetch(api_key="a-wrong-key")
        self.assertEqual(status, 400)
        self.assertIn('id="model-error"', html)
        self.assertIn("refused the credential", html)
        self.assertNotIn("a-wrong-key", html)

    def test_add_a_member_with_its_own_codex_login_and_remove_it(self):
        status, _, html = self.form(action="add", add="default-2")
        self.assertEqual(status, 200, html)
        self.assertIn('id="default-2-provider"', html)
        self.assertIn('value="remove:default-2"', html)
        self.assertNotIn('value="remove:default-1"', html)  # only the last member can go
        status, _, html = self.form(**{"entries": "default-1,default-2,vision", "new": "default-2",
                                       "default-2-provider": "openai-codex", "default-2-model": "gpt-5",
                                       "default-2-codex_auth": AUTH})
        self.assertEqual(status, 200, html)
        self.assertIn("Codex login of Default: failover member 2: added", html)
        status, headers, _ = self.request("/ai/apply", {"csrf": self.csrf(html), "pending": self.pending_of(html)})
        options = self.started[-1]["options"]
        spec = options["codex_login"][0]
        self.assertTrue(spec.startswith("2="), spec)
        self.assertEqual(Path(spec[2:], "auth.json").read_text(), AUTH)
        self.assertEqual(stat.S_IMODE(os.stat(Path(spec[2:], "auth.json")).st_mode), 0o600)
        status, _, html = self.form(action="remove:default-2", **{"entries": "default-1,default-2,vision"})
        self.assertNotIn('id="default-2-provider"', html)


if __name__ == "__main__":
    unittest.main()
