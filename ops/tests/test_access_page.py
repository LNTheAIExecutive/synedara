"""The Access page (guide Phase 7.8): local or online, the online values checked as configure checks them, the
trusted assistant hosts, the OAuth user's password, and the step left outside the server."""
import html
import json
import os
import re
import stat
from pathlib import Path
from unittest import mock

from synedara_cli.util import read_env, write_env
from synedara_console import access_page

from .test_console import ConsoleHarness

ONLINE = {"access": "online", "mcp_hostname": "mcp.synedara.test", "auth_hostname": "auth.synedara.test",
          "mcp_url": "https://mcp.synedara.test", "auth_url": "https://auth.synedara.test",
          "auth_admin_url": "http://memory.synedara.test:8752", "default_bank": "test-a",
          "trusted_hosts": "claude.ai, chatgpt.com"}


class AccessPageTest(ConsoleHarness):
    def setUp(self):
        super().setUp()
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_LAN_URL": "http://memory.synedara.test:8750",
                                                  "SYNEDARA_CONSOLE_PORT": str(self.port)})  # the harness asked for 0
        self.install.save_state(access_applied="local")  # as an install records it
        self.started = []
        patcher = mock.patch.object(access_page.jobs, "start", side_effect=self.record)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_up_account()

    def record(self, install, request, user, cleanup=()):
        entry = {"request": request, "cleanup": [str(c) for c in cleanup]}
        if request["options"].get("secrets_file"):
            entry["secrets"] = read_env(request["options"]["secrets_file"])
            entry["mode"] = stat.S_IMODE(os.stat(request["options"]["secrets_file"]).st_mode)
        self.started.append(entry)
        return f"{len(self.started):032x}"

    def post(self, path, fields):
        status, _, page = self.request("/access")
        return self.request(path, {"csrf": self.csrf(page), **fields})

    def confirmed_request(self, page):
        return json.loads(html.unescape(re.search(r'name="request" value="([^"]+)"', page).group(1)))

    def go_online(self):
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_ACCESS": "online",
                                                  "SYNEDARA_MCP_HOSTNAME": "mcp.synedara.test",
                                                  "SYNEDARA_AUTH_HOSTNAME": "auth.synedara.test",
                                                  "SYNEDARA_MCP_URL": "https://mcp.synedara.test",
                                                  "SYNEDARA_AUTH_URL": "https://auth.synedara.test",
                                                  "SYNEDARA_AUTH_ADMIN_URL": "http://memory.synedara.test:8752",
                                                  "SYNEDARA_MCP_DEFAULT_BANK": "test-a",
                                                  "SYNEDARA_DCR_TRUSTED_HOSTS": "claude.ai",
                                                  "SYNEDARA_PUBLIC_BIND": "0.0.0.0", "SYNEDARA_PUBLIC_PORT": "8751"})

    def test_the_page_at_local(self):
        status, _, page = self.request("/access")
        self.assertEqual(status, 200)
        self.assertIn("local: LAN only", page)
        for field, key, _ in access_page.wizard.ONLINE_FIELDS:
            self.assertIn(f'id="{field}"', page)
            self.assertIn(f'id="{field}-hint"', page)  # every value explained
        self.assertNotIn("Outside this server", page)
        self.assertIn('href="/access"', page)

    def test_online_values_are_checked_at_the_field(self):
        cases = (({"auth_hostname": "mcp.synedara.test", "auth_url": "https://mcp.synedara.test"}, "must differ"),
                 ({"trusted_hosts": "claude.ai,"}, None),  # a trailing comma is no host
                 ({"mcp_url": "https://elsewhere.test"}, "must use the host"),
                 ({"default_bank": "test-z"}, "configured banks"),
                 ({"trusted_hosts": "claude.ai, https://chatgpt.com"}, "not a host name"))
        for change, text in cases:
            with self.subTest(text):
                status, _, page = self.post("/access", {**ONLINE, **change})
                if text is None:
                    self.assertEqual(status, 200, page)
                    self.assertIn("SYNEDARA_DCR_TRUSTED_HOSTS=claude.ai", self.confirmed_request(page)["options"]["set"])
                    continue
                self.assertEqual(status, 400)
                self.assertIn(text, page)
                self.assertIn('class="error" id="', page)
                if text == "must differ":
                    self.assertIn('id="auth_hostname-error"', page)  # at the field, not the access choice
        self.assertEqual(self.started, [])

    def test_online_is_confirmed_then_applied(self):
        status, _, page = self.post("/access", ONLINE)
        self.assertEqual(status, 200)
        self.assertIn("SYNEDARA_ACCESS: local -&gt; online", page)
        self.assertIn("checked as free", page)
        request = self.confirmed_request(page)
        self.assertEqual(request["command"], ["configure"])
        self.assertTrue(request["options"]["leave_bank_diff"])
        self.assertIn("SYNEDARA_ACCESS=online", request["options"]["set"])
        self.assertIn("SYNEDARA_DCR_TRUSTED_HOSTS=claude.ai,chatgpt.com", request["options"]["set"])
        self.assertEqual(self.started, [])  # nothing runs before the confirmation
        status, _, _ = self.request("/jobs", {"csrf": self.csrf(page), "request": json.dumps(request)})
        self.assertEqual(status, 303)
        self.assertEqual(self.started[-1]["request"]["command"], ["configure"])

    def test_the_proxy_on_another_host_sets_the_public_bind(self):
        status, _, page = self.request("/access")
        for field in ("proxy_where", "public_bind", "proxy_address"):
            self.assertIn(f'id="{field}"', page)
        status, _, page = self.post("/access", {**ONLINE, "proxy_where": "other", "public_bind": "127.0.0.1"})
        self.assertEqual(status, 400)
        self.assertIn('id="public_bind-error"', page)
        status, _, page = self.post("/access", {**ONLINE, "proxy_where": "other", "public_bind": "0.0.0.0",
                                                "proxy_address": "192.0.2.7"})
        self.assertEqual(status, 200, page)
        assignments = self.confirmed_request(page)["options"]["set"]
        self.assertIn("SYNEDARA_PUBLIC_BIND=0.0.0.0", assignments)
        self.assertIn("SYNEDARA_PUBLIC_TRUSTED_PROXIES=192.0.2.7", assignments)
        self.go_online()  # bind 0.0.0.0: the form shows "another host" with that address
        status, _, page = self.request("/access")
        self.assertRegex(page, r'<option value="other" selected>')
        self.assertIn('id="public_bind" name="public_bind" value="0.0.0.0"', page)

    def test_a_trailing_slash_is_no_change(self):
        self.go_online()
        status, _, page = self.post("/access", {**ONLINE, "trusted_hosts": "claude.ai",
                                                "mcp_url": "https://mcp.synedara.test/",
                                                "auth_url": "https://auth.synedara.test/"})
        self.assertEqual(status, 200, page)
        assignments = self.confirmed_request(page)["options"]["set"]
        self.assertFalse([a for a in assignments if a.startswith(("SYNEDARA_MCP_URL", "SYNEDARA_AUTH_URL"))],
                         assignments)

    def test_the_outside_step_once_online(self):
        self.go_online()
        status, _, page = self.request("/access")
        self.assertIn("not applied yet", page)  # chosen, but no configure has finished with it
        self.assertNotIn("Outside this server", page)
        self.install.save_state(access_applied="online")
        status, _, page = self.request("/access")
        self.assertIn("Outside this server", page)
        for text in ("https://mcp.synedara.test", "https://auth.synedara.test", "http://memory.synedara.test:8751",
                     "keep the Host header"):
            self.assertIn(text, page)
        self.assertEqual(access_page.outside_target({"SYNEDARA_PUBLIC_BIND": "fd00::5", "SYNEDARA_PUBLIC_PORT": "8751"}),
                         "http://[fd00::5]:8751")

    def test_removing_every_trusted_host_and_back_to_local(self):
        self.go_online()
        status, _, page = self.post("/access", {**ONLINE, "trusted_hosts": ""})
        self.assertIn("SYNEDARA_DCR_TRUSTED_HOSTS=", self.confirmed_request(page)["options"]["set"])
        status, _, page = self.post("/access", {"access": "local"})
        self.assertEqual(status, 200)
        self.assertIn("their data is kept", page)
        self.assertIn("SYNEDARA_ACCESS=local", self.confirmed_request(page)["options"]["set"])

    def test_the_oauth_password(self):
        self.go_online()
        for fields, error in (({"password": "short", "password2": "short", "confirm": "yes"}, "password"),
                              ({"password": "a-long-new-password-1", "password2": "different-password-22",
                                "confirm": "yes"}, "password2"),
                              ({"password": "a-long-new-password-1", "password2": "a-long-new-password-1"}, "confirm"),
                              ({"password": " a-long-new-password-1", "password2": " a-long-new-password-1",
                                "confirm": "yes"}, "password"),  # a secrets file strips the edges
                              ({"password": " " * 14, "password2": " " * 14, "confirm": "yes"}, "password")):
            status, _, page = self.post("/access/password", fields)
            self.assertEqual(status, 400, fields)
            self.assertIn(f'id="{error}-error"', page)
        self.assertEqual(self.started, [])
        status, headers, page = self.post("/access/password", {"password": "a-long-new-password-1",
                                                               "password2": "a-long-new-password-1",
                                                               "confirm": "yes"})
        self.assertEqual(status, 303, page)
        started = self.started[-1]
        self.assertEqual(started["secrets"], {"SYNEDARA_MCP_OAUTH_USER_PASSWORD": "a-long-new-password-1"})
        self.assertEqual(started["mode"], 0o600)
        self.assertTrue(started["request"]["options"]["leave_bank_diff"])
        self.assertEqual(started["cleanup"], [str(Path(started["request"]["options"]["secrets_file"]).parent)])
        self.assertNotIn("a-long-new-password-1", json.dumps(started["request"]))

    def test_the_admin_ui_key_is_changed_here(self):
        """SYN-48 AC-1: chosen by the operator, write-only, applied by configure (only the engine is recreated)."""
        status, _, page = self.request("/access")
        self.assertIn("Admin UI key: <strong>set</strong>", page)
        self.assertIn('action="/access/admin-key"', page)
        self.assertEqual(len(re.findall(r'id="confirm[^"]*"', page)), len(set(re.findall(r'id="confirm[^"]*"', page))))
        for fields, error in (({"admin_ui_key": "short", "admin_ui_key2": "short", "confirm_admin_key": "yes"}, "admin_ui_key"),
                              ({"admin_ui_key": "a new admin key", "admin_ui_key2": "a new admin key",
                                "confirm_admin_key": "yes"}, "admin_ui_key"),
                              ({"admin_ui_key": "a-new-admin-ui-key", "admin_ui_key2": "another-admin-key",
                                "confirm_admin_key": "yes"}, "admin_ui_key2"),
                              ({"admin_ui_key": "a-new-admin-ui-key", "admin_ui_key2": "a-new-admin-ui-key"},
                               "confirm_admin_key")):
            status, _, page = self.post("/access/admin-key", fields)
            self.assertEqual(status, 400, fields)
            self.assertIn(f'id="{error}-error"', page, fields)
        self.assertEqual(self.started, [])
        status, headers, page = self.post("/access/admin-key", {"admin_ui_key": "a-new-admin-ui-key",
                                                                "admin_ui_key2": "a-new-admin-ui-key",
                                                                "confirm_admin_key": "yes"})
        self.assertEqual(status, 303, page)
        started = self.started[-1]
        self.assertEqual(started["secrets"], {"SYNEDARA_ADMIN_UI_KEY": "a-new-admin-ui-key"})
        self.assertEqual((started["mode"], started["request"]["command"]), (0o600, ["configure"]))
        self.assertNotIn("a-new-admin-ui-key", json.dumps(started["request"]))

    def test_client_keys_of_a_moved_install_are_imported_here(self):
        """SYN-48 AC-3."""
        status, _, page = self.post("/access/client-keys", {"import_tenant_key": "has space", "confirm_client_keys": "yes"})
        self.assertEqual(status, 400)
        self.assertIn('id="import_tenant_key-error"', page)
        status, _, page = self.post("/access/client-keys", {"confirm_client_keys": "yes"})
        self.assertEqual(status, 400)  # nothing given
        status, headers, page = self.post("/access/client-keys", {"import_tenant_key": "the-old-tenant-key-1",
                                                                  "import_mcp_token": "the-old-mcp-token-1",
                                                                  "confirm_client_keys": "yes"})
        self.assertEqual(status, 303, page)
        self.assertEqual(self.started[-1]["secrets"], {"SYNEDARA_TENANT_API_KEY": "the-old-tenant-key-1",
                                                      "SYNEDARA_MCP_TOKEN": "the-old-mcp-token-1"})
        self.assertNotIn("the-old-tenant-key-1", json.dumps(self.started[-1]["request"]))

    def test_no_password_change_at_local(self):
        status, _, page = self.request("/access")
        self.assertNotIn('action="/access/password"', page)
        status, _, page = self.post("/access/password", {"password": "a-long-new-password-1",
                                                         "password2": "a-long-new-password-1", "confirm": "yes"})
        self.assertEqual(status, 400)
        self.assertNotIn('href="#password"', page)  # no link to a field that is not on the page
        self.assertIn("access=local", page)
        self.assertEqual(self.started, [])
