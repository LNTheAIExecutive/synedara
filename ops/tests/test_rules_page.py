"""The Rules page (guide Phase 7.7): the operator's agent instructions in an editor, with what coding agents and
web assistants receive beside it; saved through the operations core; copied for web assistants."""
import html
import os
import re
import stat
from pathlib import Path
from unittest import mock

from synedara_cli import instructions
from synedara_cli.util import read_env, write_env
from synedara_console import rules_page

from .test_console import ConsoleHarness


class RulesPageTest(ConsoleHarness):
    def setUp(self):
        super().setUp()
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_ACCESS": "online",
                                                  "SYNEDARA_MCP_DEFAULT_BANK": "test-b"})
        (self.runtime / "instructions.md").write_text("Cite the source.\n")
        self.started = []
        patcher = mock.patch.object(rules_page.jobs, "start", side_effect=self.record)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_up_account()

    def record(self, install, request, user, cleanup=()):
        self.started.append({"request": request, "cleanup": [str(c) for c in cleanup],
                             "text": Path(request["options"]["set"]).read_text()})
        return f"{len(self.started):032x}"

    def preview(self, html_text, name):
        return html.unescape(re.search(rf'<pre id="{name}"[^>]*>(.*?)</pre>', html_text, re.S).group(1))

    def test_the_page(self):
        status, _, page = self.request("/rules")
        self.assertEqual(status, 200)
        self.assertIn('<textarea id="rules" name="rules"', page)
        self.assertIn(">Cite the source.</textarea>", page)
        settings = self.install.settings()
        self.assertEqual(self.preview(page, "preview-coding"), instructions.compose(self.install, settings))
        self.assertEqual(self.preview(page, "preview-web"), instructions.compose(self.install, settings, web=True))
        self.assertIn("default bank is `test-b`", self.preview(page, "preview-web"))
        self.assertIn('data-copy="copy-web"', page)
        saved_web = instructions.compose(self.install, settings, web=True)
        self.assertEqual(html.unescape(re.search(r'<textarea id="copy-web"[^>]*readonly[^>]*>(.*?)</textarea>', page,
                                                 re.S).group(1)), saved_web)
        self.assertNotRegex(page, r'<pre id="preview-[a-z]+"[^>]*aria-live')  # no announcement per keystroke
        self.assertIn("web assistant's own instructions", page)
        self.assertIn("next <code>synedara-client update</code> or <code>set</code>", page)
        self.assertIn('href="/rules"', page)  # in the navigation

    def test_preview_of_an_edit_saves_nothing(self):
        status, _, page = self.request("/rules")
        status, _, page = self.request("/rules", {"csrf": self.csrf(page), "action": "preview",
                                                  "rules": "Answer in English.\r\nKeep it short."})
        self.assertEqual(status, 200)
        self.assertTrue(self.preview(page, "preview-coding").startswith("Answer in English.\nKeep it short.\n\n"))
        self.assertTrue(self.preview(page, "preview-web").startswith("Answer in English."))
        self.assertEqual((self.runtime / "instructions.md").read_text(), "Cite the source.\n")
        self.assertEqual(self.started, [])
        copy = html.unescape(re.search(r'<textarea id="copy-web"[^>]*>(.*?)</textarea>', page, re.S).group(1))
        self.assertTrue(copy.startswith("Cite the source."))  # Copy takes the saved text, never an unsaved edit

    def test_save_runs_the_operation(self):
        status, _, page = self.request("/rules")
        status, headers, _ = self.request("/rules", {"csrf": self.csrf(page), "action": "save",
                                                     "rules": "Answer in English.\r\n"})
        self.assertEqual(status, 303)
        started = self.started[-1]
        self.assertEqual(started["request"]["command"], ["instructions"])
        self.assertEqual(started["text"], "Answer in English.\n")
        source = Path(started["request"]["options"]["set"])
        self.assertEqual(stat.S_IMODE(os.stat(source).st_mode), 0o600)
        self.assertEqual(started["cleanup"], [str(source)])
        status, _, page = self.request("/rules")
        self.request("/rules", {"csrf": self.csrf(page), "action": "save", "rules": ""})
        self.assertEqual(self.started[-1]["text"], "")  # empty clears

    def test_too_long_is_refused_at_the_field(self):
        status, _, page = self.request("/rules")
        status, _, page = self.request("/rules", {"csrf": self.csrf(page), "action": "save",
                                                  "rules": "x" * (instructions.MAX_BYTES + 1)})
        self.assertEqual(status, 400)
        self.assertIn('id="rules-error"', page)
        self.assertIn("at most", page)
        self.assertEqual(self.started, [])
        self.assertEqual(list((self.runtime / "console").glob("rules-*")), [])

    def test_the_script_copies_and_previews(self):
        status, _, script = self.request("/static/console.js")
        self.assertIn("navigator.clipboard.writeText", script)
        self.assertIn("window.isSecureContext", script)  # plain HTTP has no clipboard API
        self.assertIn('document.execCommand("copy")', script)
        self.assertIn("data-copy", script)
        self.assertIn("data-tail", script)
        self.assertIn("\\x1c-\\x1f\\x85", script)  # the preview strips what Python's str.strip strips
        status, _, css = self.request("/static/console.css")
        self.assertRegex(css, r"\.rules\s*\{[^}]*display:\s*grid")
        self.assertRegex(css, r"@media \(min-width: [^)]+\) \{ \.rules \{ grid-template-columns: 1fr 1fr; \} \}")
        # the previews beside the editor on a wide screen, below it on a narrow one

    def test_every_page_but_the_wizard_waits_for_a_bare_install(self):
        self.install.save_state(bare=True)
        for path in ("/rules", "/ai", "/banks", "/banks/data/test-a"):
            status, headers, _ = self.request(path)
            self.assertEqual((status, headers.get("Location")), (303, "/wizard/address"), path)
        for path in ("/jobs", "/changes"):
            self.assertEqual(self.request(path)[0], 200, path)

    def test_a_form_that_is_not_utf8_is_refused(self):
        status, _, page = self.request("/rules")
        body = f"csrf={self.csrf(page)}&action=save&rules=".encode() + b"%FF%FE"
        status, _, _ = self.raw_post("/rules", body)
        self.assertEqual(status, 400)
        self.assertEqual(self.started, [])

    def raw_post(self, path, data):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(f"{self.scheme}://127.0.0.1:{self.port}{path}", data=data,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with self.opener.open(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, dict(e.headers), e.read().decode()
