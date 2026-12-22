"""The setup wizard (guide Phase 7.3): step order, the core's errors at the field, nothing written before the
summary, resume with secrets kept and never shown, and apply as an install job."""
import hashlib
import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli.settings import REPO
from synedara_cli.util import read_env
from synedara_console import wizard

from .test_console import ConsoleHarness

PROVIDERS = [{"name": "openai", "requires_key": True, "default_model": "gpt-4o-mini"},
             {"name": "ollama", "requires_key": False, "default_model": "gemma3:12b"},
             {"name": "openai-codex", "requires_key": False, "default_model": "gpt-5"}]
STEPS = ["address", "ai", "banks", "rules", "access", "schedules", "summary"]
OLLAMA = "http://192.0.2.5:11434/v1"
ADMIN_KEY = "an-admin-ui-key-chosen"
LOGINS = {"admin_ui_key": ADMIN_KEY, "admin_ui_key2": ADMIN_KEY}
MEMBER = {"entries": "default-1", "default-1-provider": "ollama", "default-1-model": "gemma3:12b",
          "default-1-base_url": OLLAMA}


def install_files(runtime):
    root = Path(runtime)
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and p.relative_to(root).parts[0] not in ("console", "logs")}


class WizardTest(ConsoleHarness):
    def setUp(self):
        super().setUp()
        (self.runtime / "banks.json").unlink()
        (self.runtime / "state.json").write_text(json.dumps({"bare": True}))
        (self.runtime / "settings.env").write_text("")  # as the bare install leaves it (the port came from make_server)
        patcher = mock.patch.object(wizard, "provider_list", return_value=PROVIDERS)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.started = []
        patcher = mock.patch.object(wizard.jobs, "start", side_effect=lambda install, request, user, cleanup=():
                                    (self.started.append(request), "0" * 32)[1])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_up_account()

    def step(self, name, data):
        status, _, html = self.request(f"/wizard/{name}")
        self.assertEqual(status, 200, name)
        return self.request(f"/wizard/{name}", {"csrf": self.csrf(html), **data})

    def complete(self, until=None):
        steps = [("address", {"lan_url": "http://memory.synedara.test:8750"}),
                 ("ai", {"ai": "on", "provider": "openai", "model": "gpt-4o-mini", "api_key": "a-wizard-credential",
                         **MEMBER}),
                 ("banks", {"banks": "team-a: Notes of team A | Team A's decisions\nteam-b:"}),
                 ("rules", {"rules": "Store decisions, not chatter."}),
                 ("access", {"access": "local", **LOGINS}),
                 ("schedules", {"schedule": "on", "guard": "30 3 * * *", "check": "0 4 * * *"})]
        for name, data in steps:
            if name == until:
                return
            status, headers, html = self.step(name, data)
            self.assertEqual(status, 303, f"{name}: {html}")

    def test_after_the_account_the_wizard_comes_first(self):
        status, headers, _ = self.request("/")
        self.assertEqual((status, headers.get("Location")), (303, "/wizard/address"))

    def test_steps_come_in_order_and_each_leads_to_the_next(self):
        status, _, html = self.request("/wizard/address")
        positions = [html.index(f'href="/wizard/{s}"') for s in STEPS]
        self.assertEqual(positions, sorted(positions))
        status, headers, _ = self.step("address", {"lan_url": "http://memory.synedara.test:8750"})
        self.assertEqual(headers.get("Location"), "/wizard/ai")

    def test_each_step_shows_the_core_error_at_the_field(self):
        cases = [("address", {"lan_url": "memory.synedara.test/x"}, "lan_url", "without a path"),
                 ("ai", {"ai": "on", "provider": "no-such-provider"}, "provider", "not offered"),
                 ("ai", {"ai": "on", "provider": "openai", "api_key": ""}, "api_key", "needs a credential"),
                 ("ai", {"ai": "on", "provider": "ollama", "extra": "PATH=/x"}, "extra", "not an engine setting"),
                 ("ai", {"ai": "on", "provider": "openai", "api_key": "k", "model": ""}, "model", "gpt-4o-mini"),
                 ("ai", {"ai": "on", "provider": "ollama", "model": "m"}, "base_url", "needs its base URL"),
                 ("ai", {"ai": "on", "provider": "ollama", "model": "m", "base_url": OLLAMA,
                         "extra": "HINDSIGHT_API_LLM_1_PROVIDER=ollama"}, "extra", "set on their own"),
                 ("banks", {"banks": ""}, "banks", "banks must not be empty"),
                 ("banks", {"banks": "bad id!: x"}, "banks", "invalid bank id"),
                 ("rules", {"rules": "x" * (40 * 1024)}, "rules", "at most"),
                 ("access", {"access": "online"}, "access", "access=online needs"),
                 ("schedules", {"schedule": "on", "guard": "every day", "check": "0 4 * * *"}, "guard", "5 fields")]
        before = install_files(self.runtime)
        for name, data, field, message in cases:
            if name == "access":
                self.complete(until="access")
            status, _, html = self.step(name, data)
            self.assertEqual(status, 400, (name, data))
            self.assertIn(f'id="{field}-error"', html, (name, data))
            self.assertIn(message, html, (name, data))
        self.assertEqual(install_files(self.runtime), before, "a step wrote to the install")

    def test_resume_keeps_values_and_never_shows_secrets(self):
        self.complete(until="banks")
        self.jar.clear()
        self.log_in()
        status, _, html = self.request("/wizard/ai")
        self.assertIn('value="openai"', html)
        self.assertNotIn("a-wizard-credential", html)
        self.assertIn("set", html)
        for name in ("wizard.json", "wizard-secrets.json"):
            path = self.runtime / "console" / name
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, name)
        self.assertNotIn("a-wizard-credential", (self.runtime / "console" / "wizard.json").read_text())
        status, headers, _ = self.step("ai", {"ai": "on", "provider": "openai", "model": "gpt-4o-mini", "api_key": ""})
        self.assertEqual(status, 303)  # an empty credential field keeps the stored one

    def test_the_summary_hides_secrets_and_apply_starts_the_install(self):
        self.complete()
        before = install_files(self.runtime)
        status, _, html = self.request("/wizard/summary")
        self.assertEqual(status, 200)
        self.assertNotIn("a-wizard-credential", html)
        self.assertIn("team-a", html)
        self.assertEqual(install_files(self.runtime), before)
        status, headers, _ = self.request("/wizard/summary", {"csrf": self.csrf(html)})
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/jobs/" + "0" * 32)
        request = self.started[-1]
        self.assertEqual(request["command"], ["install"])
        options = request["options"]
        self.assertTrue(options["schedule"])
        inputs = self.runtime / "console" / "wizard-input"
        for key, name in (("settings", "settings.env"), ("banks_file", "banks.json"),
                          ("instructions", "instructions.md"), ("llm_env", "llm.env")):
            self.assertEqual(options[key], str(inputs / name))
            self.assertEqual(stat.S_IMODE(os.stat(inputs / name).st_mode), 0o600, name)
        settings = read_env(inputs / "settings.env")
        self.assertEqual((settings["SYNEDARA_AI"], settings["SYNEDARA_LLM_PROVIDER"], settings["SYNEDARA_LAN_URL"]),
                         ("on", "openai", "http://memory.synedara.test:8750"))
        llm = read_env(inputs / "llm.env")
        self.assertEqual(llm["HINDSIGHT_API_LLM_API_KEY"], "a-wizard-credential")
        self.assertEqual(llm["HINDSIGHT_API_LLM_1_MODEL"], "gemma3:12b")
        self.assertEqual(llm["HINDSIGHT_API_LLM_STRATEGY"], '{"mode":"failover"}')  # §1: members need it
        banks = json.loads((inputs / "banks.json").read_text())
        self.assertEqual(banks, [{"id": "team-a", "mission": "Notes of team A", "purpose": "Team A's decisions"},
                                 {"id": "team-b"}])
        self.assertEqual((inputs / "instructions.md").read_text(), "Store decisions, not chatter.")

    def test_the_install_records_only_answers_that_change_a_setting(self):
        # a first install that stopped had set the guard time; the answers keep access and the check time default
        (self.runtime / "settings.env").write_text("SYNEDARA_SCHEDULE_GUARD=0 2 * * *\n")
        self.complete()
        status, _, html = self.request("/wizard/summary")
        self.assertEqual(self.request("/wizard/summary", {"csrf": self.csrf(html)})[0], 303)
        settings = read_env(self.runtime / "console" / "wizard-input" / "settings.env")
        self.assertEqual(settings, {"SYNEDARA_LAN_URL": "http://memory.synedara.test:8750", "SYNEDARA_AI": "on",
                                    "SYNEDARA_LLM_PROVIDER": "openai", "SYNEDARA_SCHEDULE_GUARD": "30 3 * * *"})

    def test_a_codex_login_is_uploaded_and_never_shown(self):
        self.complete(until="ai")
        status, _, html = self.request("/wizard/ai")
        auth_json = json.dumps({"auth_mode": "chatgpt", "tokens": {"refresh_token": "a-refresh-token"}})
        status, headers, html = self.request("/wizard/ai", {"csrf": self.csrf(html), "ai": "on",
                                                            "provider": "openai-codex", "model": "gpt-5",
                                                            "codex_auth": auth_json})
        self.assertEqual(status, 303, html)
        self.complete_from("banks")
        status, _, html = self.request("/wizard/summary")
        self.assertNotIn("a-refresh-token", html)
        self.request("/wizard/summary", {"csrf": self.csrf(html)})
        options = self.started[-1]["options"]
        login = Path(options["codex_login"][0])
        self.assertEqual(json.loads((login / "auth.json").read_text())["tokens"]["refresh_token"], "a-refresh-token")
        self.assertEqual(stat.S_IMODE(os.stat(login / "auth.json").st_mode), 0o600)

    def complete_from(self, first):
        steps = [("banks", {"banks": "team-a:"}), ("rules", {"rules": ""}), ("access", {"access": "local", **LOGINS}),
                 ("schedules", {"schedule": "off", "guard": "30 3 * * *", "check": "0 4 * * *"})]
        names = [n for n, _ in steps]
        for name, data in steps[names.index(first):]:
            self.assertEqual(self.step(name, data)[0], 303, name)

    def test_the_connection_test_runs_as_a_job(self):
        self.complete(until="banks")
        status, _, html = self.request("/wizard/ai")
        status, headers, _ = self.request("/wizard/ai/test", {"csrf": self.csrf(html)})
        self.assertEqual((status, headers["Location"]), (303, "/wizard/ai"))  # never the generic job page
        request = self.started[-1]
        self.assertEqual(request["command"], ["llm", "test"])
        self.assertEqual(request["options"]["provider"], "openai")
        self.assertNotIn("discard_env", request["options"])
        env = Path(request["options"]["llm_env"])
        self.assertEqual(stat.S_IMODE(os.stat(env).st_mode), 0o600)

    def test_a_finished_install_offers_the_next_step(self):
        from synedara_console import pages
        job = {"id": "x", "command": ["install"], "status": "ok", "started": "t", "user": "admin", "events": [],
               "count": 0, "result": {"findings": []}}
        self.assertIn("Next step", pages.job_page("admin", "token", job))
        self.assertNotIn("Synedara is installed", pages.job_page("admin", "token", {**job, "status": "failed"}))

    def test_the_provider_list_loads_as_a_job_and_is_read_from_its_output(self):
        store = wizard.Store(self.install)
        mock.patch.stopall()  # the real provider_list from here on
        self.started.clear()
        with mock.patch.object(wizard.engine_facts.jobs, "start", side_effect=lambda install, request, user, cleanup=():
                               (self.started.append(request), "f" * 32)[1]):
            status, _, html = self.request("/wizard/ai")
            self.assertIn("/wizard/ai/providers", html)  # nothing is pulled while the page opens
            status, headers, _ = self.request("/wizard/ai/providers", {"csrf": self.csrf(html)})
        self.assertEqual((status, self.started[-1]["command"]), (303, ["llm", "providers"]))
        finished = {"status": "ok", "events": [{"event": "line", "text": json.dumps(PROVIDERS)}]}
        with mock.patch.object(wizard.engine_facts.jobs, "status", return_value=finished):
            self.assertEqual(wizard.provider_list(store), PROVIDERS)
        cached = json.loads((self.runtime / "console" / "providers.json").read_text())
        self.assertEqual(cached["providers"], PROVIDERS)  # kept: read once

    def test_ai_step_errors_without_the_list_and_keeps_what_was_typed(self):
        mock.patch.stopall()
        status, _, html = self.request("/wizard/ai")
        status, _, html = self.request("/wizard/ai", {"csrf": self.csrf(html), "ai": "on", "provider": "openai",
                                                      "extra": "HINDSIGHT_API_LLM_1_MODEL=typed-model"})
        self.assertEqual(status, 400)
        self.assertIn("provider list first", html)
        self.assertIn("HINDSIGHT_API_LLM_1_MODEL=typed-model", html)

    ONLINE = {"access": "online", "mcp_hostname": "mcp.synedara.test", "auth_hostname": "auth.synedara.test",
              "mcp_url": "https://mcp.synedara.test", "auth_url": "https://auth.synedara.test",
              "auth_admin_url": "http://memory.synedara.test:8752", "default_bank": "team-a",
              "trusted_hosts": "claude.ai", **LOGINS, "oauth_password": "a-sign-in-password",
              "oauth_password2": "a-sign-in-password"}

    def test_online_asks_where_the_proxy_runs(self):
        self.complete(until="access")
        status, _, html = self.request("/wizard/access")
        for field in ("proxy_where", "public_bind", "proxy_address"):
            self.assertIn(f'id="{field}"', html)
        cases = (({"proxy_where": "other", "public_bind": "127.0.0.1"}, "public_bind", "cannot reach"),
                 ({"proxy_where": "other", "public_bind": "not-an-ip"}, "public_bind", "must be an IP address"),
                 ({"proxy_where": "other", "public_bind": "192.0.2.77"}, "public_bind", "not an address of this server"),
                 ({"proxy_where": "other", "public_bind": "0.0.0.0", "proxy_address": "a proxy"}, "proxy_address",
                  "SYNEDARA_PUBLIC_TRUSTED_PROXIES"))
        for change, field, text in cases:
            with self.subTest(text):
                status, _, html = self.step("access", {**self.ONLINE, **change})
                self.assertEqual(status, 400, html)
                self.assertIn(f'id="{field}-error"', html)
                self.assertIn(text, html)
        status, _, html = self.step("access", {**self.ONLINE, "proxy_where": "other", "public_bind": "0.0.0.0",
                                               "proxy_address": "192.0.2.7"})
        self.assertEqual(status, 303, html)
        settings = wizard.candidate_settings(wizard.Store(self.install).values())
        self.assertEqual(settings["SYNEDARA_PUBLIC_BIND"], "0.0.0.0")
        self.assertEqual(settings["SYNEDARA_PUBLIC_TRUSTED_PROXIES"], "192.0.2.7")
        self.complete_from("schedules")
        status, _, html = self.request("/wizard/summary")
        self.assertIn("forward both https://mcp.synedara.test and https://auth.synedara.test to "
                      "http://memory.synedara.test:8751", html)
        self.assertIn("keep the Host header", html)

    def test_a_proxy_on_this_server_keeps_the_loopback_listener(self):
        self.complete(until="access")
        status, _, html = self.step("access", {**self.ONLINE, "proxy_where": "this"})
        self.assertEqual(status, 303, html)
        settings = wizard.candidate_settings(wizard.Store(self.install).values())
        self.assertEqual(settings["SYNEDARA_PUBLIC_BIND"], "127.0.0.1")
        self.assertEqual(settings["SYNEDARA_PUBLIC_TRUSTED_PROXIES"], "private_ranges")
        status, _, html = self.step("access", {"access": "local", **LOGINS})
        self.assertNotIn("SYNEDARA_PUBLIC_BIND", wizard.candidate_settings(wizard.Store(self.install).values()))

    def test_the_bank_step_explains_each_key_and_offers_the_example(self):
        self.complete(until="banks")
        status, _, html = self.request("/wizard/banks")
        self.assertEqual(status, 200)
        self.assertIn('href="/banks-example.json" download', html)
        for key in ("id", "mission", "template", "webhooks", "page_trigger", "purpose"):
            self.assertIn(f"<code>{key}</code>", html)
        self.assertIn("the simple lines are enough", html)
        status, headers, body = self.request("/banks-example.json")
        self.assertEqual(status, 200)
        self.assertIn('attachment; filename="banks.json"', headers["Content-Disposition"])
        self.assertEqual(json.loads(body), json.loads((REPO / "docs" / "examples" / "banks.json").read_text()))

    def test_the_bank_step_takes_a_full_banks_file(self):
        full = [{"id": "team-a", "purpose": "A", "template": {"version": "1", "bank": {"retain_mission": "Decisions."}}}]
        status, _, html = self.step("banks", {"banks": "", "banks_json": "[{\"id\": \"bad id!\"}]"})
        self.assertEqual(status, 400)
        self.assertIn('id="banks_json-error"', html)
        self.complete(until="banks")
        self.assertEqual(self.step("banks", {"banks": "", "banks_json": json.dumps(full)})[0], 303)
        self.complete_from("rules")
        status, _, html = self.request("/wizard/summary")
        self.request("/wizard/summary", {"csrf": self.csrf(html)})
        banks = json.loads(Path(self.started[-1]["options"]["banks_file"]).read_text())
        self.assertEqual(banks, full)

    def test_a_set_marker_without_a_stored_value_is_refused(self):
        status, _, html = self.step("ai", {"ai": "on", "provider": "ollama", "model": "m", "base_url": OLLAMA,
                                           "extra": "HINDSIGHT_API_LLM_TIMEOUT=<set>"})
        self.assertEqual(status, 400)
        self.assertIn("none is stored", html)

    def test_the_codex_test_is_refused_by_the_server(self):
        self.complete(until="ai")
        auth_json = json.dumps({"auth_mode": "chatgpt", "tokens": {"refresh_token": "r"}})
        self.assertEqual(self.step("ai", {"ai": "on", "provider": "openai-codex", "model": "gpt-5",
                                          "codex_auth": auth_json})[0], 303)
        status, _, html = self.request("/wizard/ai")
        status, _, html = self.request("/wizard/ai/test", {"csrf": self.csrf(html)})
        self.assertEqual(status, 400)
        self.assertIn("verified during the install", html)
        self.assertEqual([r for r in self.started if r["command"] == ["llm", "test"]], [])

    def test_the_ai_step_shows_its_current_setup_and_the_test_on_the_step(self):
        self.complete(until="banks")
        html = self.request("/wizard/ai")[2]
        self.assertIn("Current setup", html)
        self.assertIn("Primary LLM: openai, model gpt-4o-mini, credential set", html)
        self.assertIn(f"Default: failover member 1: ollama, model gemma3:12b, base URL {OLLAMA}", html)
        self.assertIn('id="default-1-base_url"', html)  # every LLM with its own fields, prefilled
        self.assertNotIn("a-wizard-credential", html)
        self.request("/wizard/ai/test", {"csrf": self.csrf(html)})
        running = {"id": "0" * 32, "status": "running", "started": "now", "count": 0, "result": None, "events": []}
        with mock.patch.object(wizard.jobs, "status", return_value=running):
            html = self.request("/wizard/ai")[2]
        self.assertIn('data-job="' + "0" * 32 + '"', html)
        done = {**running, "status": "ok", "result": {}, "events": [
            {"event": "line", "text": "ok      LLM primary openai/gpt-4o-mini"}]}
        with mock.patch.object(wizard.jobs, "status", return_value=done):
            html = self.request("/wizard/ai")[2]
        self.assertIn("ok      LLM primary openai/gpt-4o-mini", html)  # the per-LLM result, on the step
        self.assertIn("Last connection test: ok", html)

    def test_fetch_models_on_the_step(self):
        from .test_models import KEY, FakeProvider
        fake = FakeProvider()
        self.addCleanup(fake.close)
        patcher = mock.patch.object(wizard.llm_entries, "loopback", return_value=False)  # the fake is on 127.0.0.1
        patcher.start()
        self.addCleanup(patcher.stop)
        status, _, html = self.request("/wizard/ai")
        status, _, html = self.request("/wizard/ai", {"csrf": self.csrf(html), "ai": "on", "provider": "openai",
                                                      "model": "", "api_key": KEY, "base_url": fake.base + "/v1",
                                                      "entries": "", "action": "fetch:"})
        self.assertEqual(status, 200, html)
        self.assertIn('<option value="gpt-b">gpt-b</option>', html)
        self.assertNotIn(KEY, html)
        status, headers, html = self.step("ai", {"ai": "on", "provider": "openai", "model": "gpt-b", "api_key": "",
                                                 "base_url": fake.base + "/v1", "entries": ""})
        self.assertEqual(status, 303, html)  # the key typed for the fetch was kept on the server
        env = json.loads((self.runtime / "console" / "wizard-secrets.json").read_text())["llm_env"]
        self.assertEqual(env["HINDSIGHT_API_LLM_API_KEY"], KEY)
        self.assertFalse((self.runtime / "console" / "wizard-draft.json").exists())

    def test_a_member_codex_login_reaches_the_install(self):
        self.complete(until="ai")
        auth_json = json.dumps({"tokens": {"refresh_token": "a-member-token"}})
        status, _, html = self.step("ai", {"ai": "on", "provider": "openai", "model": "gpt-4o-mini", "api_key": "k",
                                           "entries": "default-1", "new": "default-1",
                                           "default-1-provider": "openai-codex", "default-1-model": "gpt-5",
                                           "default-1-codex_auth": auth_json})
        self.assertEqual(status, 303, html)
        self.complete_from("banks")
        status, _, html = self.request("/wizard/summary")
        self.assertNotIn("a-member-token", html)
        self.assertIn("Codex login set", html)
        self.request("/wizard/summary", {"csrf": self.csrf(html)})
        spec = self.started[-1]["options"]["codex_login"][0]
        self.assertTrue(spec.startswith("1="), spec)
        self.assertIn("a-member-token", (Path(spec[2:]) / "auth.json").read_text())
        llm = read_env(Path(self.started[-1]["options"]["llm_env"]))
        self.assertEqual(llm["HINDSIGHT_API_LLM_STRATEGY"], '{"mode":"failover"}')

    def test_answers_saved_by_the_earlier_ai_step_install_as_before(self):
        store = wizard.Store(self.install)
        store.save(values={"ai": "on", "provider": "openai", "model": "gpt-4o-mini"},
                   secrets={"api_key": "k", "codex_auth": '{"tokens": {"r": "1"}}',  # left from another provider
                            "extra": "HINDSIGHT_API_LLM_1_PROVIDER=ollama\nHINDSIGHT_API_LLM_1_MODEL=m"})
        env, codex = wizard.llm_state(store.values(), store.secrets())
        self.assertEqual(env["HINDSIGHT_API_LLM_STRATEGY"], '{"mode":"failover"}')
        self.assertEqual(codex, {})  # written only for openai-codex, as before
        store.save(values={"provider": "openai-codex"})
        self.assertEqual(wizard.llm_state(store.values(), store.secrets())[1], {"": '{"tokens": {"r": "1"}}'})

    def test_the_summary_rechecks_every_step_and_links_to_it(self):
        """SYN-41 AC-2: a bank removed after the access step named it as the default bank."""
        self.complete(until="schedules")
        status, _, html = self.request("/wizard/access")
        status, headers, html = self.request("/wizard/access", {"csrf": self.csrf(html), **self.ONLINE})
        self.assertEqual(status, 303, html)
        self.assertEqual(self.step("banks", {"banks": "team-b:"})[0], 303)
        self.assertEqual(self.step("schedules", {"schedule": "off", "guard": "30 3 * * *", "check": "0 4 * * *"})[0],
                         303)
        status, _, html = self.request("/wizard/summary")
        self.assertIn('href="/wizard/access#default_bank"', html)
        self.assertNotIn('action="/wizard/summary"', html)  # no Install button while a step is refused
        status, _, html = self.request("/wizard/summary", {"csrf": self.csrf(html)})
        self.assertEqual(status, 400)
        self.assertEqual([r for r in self.started if r["command"] == ["install"]], [])

    def test_a_second_install_click_goes_to_the_running_job(self):
        """SYN-41 AC-4."""
        self.complete()
        status, _, html = self.request("/wizard/summary")
        self.request("/wizard/summary", {"csrf": self.csrf(html)})
        running = {"id": "0" * 32, "status": "running", "started": "now", "count": 0, "result": None, "events": []}
        with mock.patch.object(wizard.jobs, "status", return_value=running):
            status, headers, _ = self.request("/wizard/summary", {"csrf": self.csrf(html)})
        self.assertEqual((status, headers["Location"]), (303, "/jobs/" + "0" * 32))
        self.assertEqual(len([r for r in self.started if r["command"] == ["install"]]), 1)

    def test_the_install_job_page_links_on_or_back(self):
        """SYN-41 AC-7."""
        from synedara_console import pages
        job = {"id": "x", "command": ["install"], "status": "ok", "started": "t", "user": "admin", "events": [],
               "count": 0, "result": {"findings": []}}
        self.assertIn('<a href="/machines">Machines page</a>', pages.job_page("admin", "token", job))
        failed = pages.job_page("admin", "token", {**job, "status": "failed", "result": {"error": "x"}})
        self.assertIn('<a href="/wizard/summary">', failed)

    def test_the_address_typed_in_the_wizard_is_accepted_at_once(self):
        """SYN-41 AC-6: no Console restart for the address the wizard saved; the 421 page names the hosts."""
        self.assertEqual(self.request("/login", headers={"Host": "memory.synedara.test:8754"})[0], 421)
        self.complete(until="ai")
        self.assertNotEqual(self.request("/login", headers={"Host": "memory.synedara.test:8754"})[0], 421)
        status, _, html = self.request("/login", headers={"Host": "other.synedara.test"})
        self.assertEqual(status, 421)
        self.assertIn("memory.synedara.test", html)

    def test_the_access_step_asks_the_logins_a_person_types(self):
        """SYN-48 AC-1 to AC-3: the admin UI key, the OAuth user's password at online, optional client keys of an
        install being moved; written once to the install's secrets file, never shown again."""
        self.complete(until="access")
        html = self.request("/wizard/access")[2]
        for field in ("admin_ui_key", "admin_ui_key2", "oauth_password", "import_tenant_key", "import_mcp_token"):
            self.assertIn(f'id="{field}"', html)
        self.assertIn("synedara-mcp", html)  # the user name web assistants sign in with
        cases = [({"access": "local"}, "admin_ui_key", "is empty"),
                 ({"access": "local", "admin_ui_key": "short", "admin_ui_key2": "short"}, "admin_ui_key", "at least"),
                 ({"access": "local", "admin_ui_key": ADMIN_KEY, "admin_ui_key2": "other"}, "admin_ui_key2", "differ"),
                 ({**self.ONLINE, "oauth_password": "", "oauth_password2": ""}, "oauth_password", "is empty"),
                 ({"access": "local", **LOGINS, "import_tenant_key": "has a space"}, "import_tenant_key", "no spaces")]
        for form, field, text in cases:
            status, _, html = self.step("access", form)
            self.assertEqual(status, 400, form)
            self.assertIn(f'id="{field}-error"', html, form)
            self.assertIn(text, html, form)
        status, _, html = self.step("access", {**self.ONLINE, "proxy_where": "this",
                                               "import_tenant_key": "the-old-tenant-key-1",
                                               "import_mcp_token": "the-old-mcp-token-1"})
        self.assertEqual(status, 303, html)
        html = self.request("/wizard/access")[2]
        for value in (ADMIN_KEY, "a-sign-in-password", "the-old-tenant-key-1"):
            self.assertNotIn(value, html)
        self.assertIn("set: leave empty to keep it", html)
        status, _, html = self.step("access", {**self.ONLINE, "proxy_where": "this", "admin_ui_key": "",
                                               "admin_ui_key2": "", "oauth_password": "", "oauth_password2": ""})
        self.assertEqual(status, 303, html)  # empty fields keep what was given
        self.complete_from("schedules")
        status, _, html = self.request("/wizard/summary")
        self.assertIn("Admin UI key: set", html)
        self.assertIn("Client keys: imported from the install being moved", html)
        self.assertNotIn(ADMIN_KEY, html)
        self.request("/wizard/summary", {"csrf": self.csrf(html)})
        path = Path(self.started[-1]["options"]["secrets_file"])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(read_env(path), {"SYNEDARA_ADMIN_UI_KEY": ADMIN_KEY,
                                          "SYNEDARA_MCP_OAUTH_USER_PASSWORD": "a-sign-in-password",
                                          "SYNEDARA_TENANT_API_KEY": "the-old-tenant-key-1",
                                          "SYNEDARA_MCP_TOKEN": "the-old-mcp-token-1"})

    def test_no_wizard_once_installed(self):
        (self.runtime / "state.json").write_text(json.dumps({"bare": False}))
        status, _, _ = self.request("/")
        self.assertEqual(status, 200)
        self.assertEqual(self.request("/wizard/address")[0], 303)


if __name__ == "__main__":
    unittest.main()
