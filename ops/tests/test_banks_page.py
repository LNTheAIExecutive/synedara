"""The Banks page (guide Phase 7.5): the list with counts, drift and admin UI links; add and edit with the
schema-driven forms or raw JSON, a preview job and Apply; removals; webhook secrets; unlist; delete with the id
typed; drift kept or reverted."""
import json
import os
import stat
import time
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from synedara_cli import banks as bankfile
from synedara_cli.util import read_env, write_env
from synedara_console import banks_page

from .support import TEMPLATE_SCHEMA, StubEngine
from .test_console import ConsoleHarness

HOOK = "https://hooks.synedara.test/notify-secret-path"
TOKEN = "Bearer header-secret-value"


class FormFields(HTMLParser):
    """The fields of the form whose `mode` is the one asked for, as a browser submits them (text areas with CRLF
    line ends)."""

    def __init__(self, html, mode):
        super().__init__()
        self.mode, self.form, self.values, self.select, self.area = mode, None, {}, None, None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.form = {}
        elif self.form is None:
            return
        elif tag == "input":
            self.form[attrs["name"]] = attrs.get("value", "")
        elif tag == "select":
            self.select = attrs["name"]
        elif tag == "option" and self.select and "selected" in attrs:
            self.form[self.select] = attrs["value"]
        elif tag == "textarea":
            self.area = attrs["name"]
            self.form[self.area] = ""

    def handle_endtag(self, tag):
        if tag == "form":
            if self.form and self.form.get("mode") == self.mode:
                self.values = self.form
            self.form = None
        elif tag == "select":
            self.select = None
        elif tag == "textarea":
            self.area = None

    def handle_data(self, data):
        if self.form is not None and self.area:
            self.form[self.area] += data.replace("\n", "\r\n")


class BanksPageTest(ConsoleHarness):
    def setUp(self):
        super().setUp()
        self.engine = StubEngine()
        self.addCleanup(self.engine.close)
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_LAN_PORT": str(self.engine.port),
                                                  "SYNEDARA_LAN_URL": "http://memory.synedara.test:8750"})
        self.banks = [{"id": "test-a", "name": "Team A \u2014 record", "purpose": "Team A", "page_trigger": "manual",
                       "template": {"version": "1", "bank": {"retain_mission": "Decisions.\nAnd owners.",
                                                             "enable_observations": False, "consolidation_llm_batch_size": 7,
                                                             "recall_budget_adaptive_low": 1},
                                    "mental_models": [],
                                    "directives": [{"name": "be brief", "content": "Answer briefly."}]},
                       "webhooks": [{"url": HOOK, "secret_key": "SYNEDARA_WEBHOOK_SECRET_X",
                                     "http_config": {"headers": {"Authorization": TOKEN}}}]},
                      {"id": "test-b", "mission": "What B decided", "webhooks": []},
                      {"id": "test-c", "mission": ""}]
        (self.runtime / "banks.json").write_text(json.dumps(self.banks))
        for bank in ("test-a", "test-b", "test-c"):
            self.engine.banks[bank] = {"config": {}}
        self.engine.stats["test-a"] = {"total_documents": 3, "total_nodes": 40}
        self.started, self.sweep_on_start = [], False
        patcher = mock.patch.object(banks_page.jobs, "start", side_effect=self.record)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_up_account()

    def record(self, install, request, user, cleanup=()):
        if self.sweep_on_start:  # another request's sweep, while this job is being started
            banks_page.sweep(install)
            self.assertTrue(Path(request["options"]["banks_file"]).exists())
        self.started.append({"request": request, "cleanup": [str(c) for c in cleanup]})
        return f"{len(self.started):032x}"

    def post(self, path, page, fields):
        status, _, html = self.request(page)
        return self.request(path, {"csrf": self.csrf(html), **fields})

    def candidate(self, bank_id):
        return next(b for b in json.loads(Path(self.started[-1]["request"]["options"]["banks_file"]).read_text())
                    if b["id"] == bank_id)

    def test_the_list(self):
        (self.runtime / "last-check.json").write_text(json.dumps({"time": "t", "failed": True, "findings": [
            {"level": "FAIL", "message": "bank test-a: bank.retain_mission: file \"x\", live \"y\" (apply ...)"},
            {"level": "INFO", "message": "bank test-a: directives not in the banks file (kept): added-in-ui"}]}))
        status, _, html = self.request("/banks")
        self.assertEqual(status, 200)
        for text in ("Team A \u2014 record", "Team A", "manual", "nightly", "1 difference, 1 change outside the file",
                     "test-b"):
            self.assertIn(text, html)
        self.assertIn('href="/banks/edit/test-a"', html)
        self.assertRegex(html, r">3<")  # documents
        for query in ("?view=documents", "?view=knowledge&amp;knowledgeTab=models"):
            self.assertIn(f'href="http://memory.synedara.test:8750/banks/test-a{query}"', html)
        self.assertIn('aria-label="test-a: documents in the admin UI"', html)
        self.assertNotIn("notify-secret-path", html)
        (self.runtime / "last-check.json").write_text("{not json")
        status, _, html = self.request("/banks")
        self.assertEqual(status, 200)
        self.assertIn("not checked yet", html)

    def test_add_explains_each_key_and_offers_the_example(self):
        status, _, html = self.request("/banks/new")
        self.assertEqual(status, 200)
        self.assertIn('href="/banks-example.json" download', html)
        for key in ("id", "name", "mission", "template", "webhooks", "page_trigger", "purpose"):
            self.assertIn(f"<code>{key}</code>", html)
        self.assertIn("id, purpose and mission are enough", html)
        status, headers, body = self.request("/banks-example.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)[0]["id"], "notes")

    def test_add_previews_then_applies(self):
        status, headers, html = self.post("/banks/new", "/banks/new", {"bank_id": "test-n", "purpose": "Team C",
                                                                        "name": " Team C \u2014 notes ",
                                                                        "mission": "Notes of C", "start": "copy:test-a"})
        self.assertEqual(status, 303, html)
        preview = self.started[-1]["request"]
        self.assertEqual(self.candidate("test-n")["name"], "Team C \u2014 notes")  # the copy's name is not taken
        self.assertEqual(preview["command"], ["configure"])
        self.assertTrue(preview["options"]["preview"])
        added = self.candidate("test-n")
        self.assertEqual((added["purpose"], added["mission"]), ("Team C", "Notes of C"))
        self.assertEqual(added["template"]["directives"], [{"name": "be brief", "content": "Answer briefly."}])
        self.assertEqual(stat.S_IMODE(os.stat(preview["options"]["banks_file"]).st_mode), 0o600)
        review = headers["Location"]
        status, _, html = self.request(review)
        self.assertEqual(status, 200)
        status, headers, _ = self.request(review + "/apply", {"csrf": self.csrf(html)})
        self.assertEqual(status, 303)
        apply = self.started[-1]
        self.assertEqual(apply["request"]["command"], ["configure"])
        self.assertTrue(apply["request"]["options"]["accept_bank_diff"])
        self.assertNotIn("preview", apply["request"]["options"])
        self.assertEqual(apply["request"]["options"]["banks_file"], preview["options"]["banks_file"])
        self.assertEqual(apply["request"]["options"]["if_banks_unchanged"],
                         bankfile.file_digest(self.runtime / "banks.json"))
        self.assertTrue(any(Path(preview["options"]["banks_file"]).is_relative_to(c) for c in apply["cleanup"]))
        status, _, _ = self.request(review + "/apply", {"csrf": self.csrf(html)})
        self.assertEqual(status, 400)  # one review, one apply

    def preview_job(self, job_id, preview=None):
        """The preview job's files as jobs.start leaves them: running (this process) until `preview` gives its
        result."""
        folder = self.runtime / "console" / "jobs"
        folder.mkdir(exist_ok=True)
        (folder / f"{job_id}.json").write_text(json.dumps({
            "id": job_id, "command": ["configure"], "user": "admin", "started": "2026-12-09T14:56:17+00:00",
            "pid": os.getpid(), "process_start": banks_page.jobs.process_start(os.getpid()), "cleanup": [],
            "request": {"command": ["configure"]}}))
        events = [{"event": "line", "stream": "out", "text": "Preview of `synedara configure`:"}]
        if preview is not None:
            events.append({"event": "result", "outcome": "ok", "exit_code": 0, "error": None, "findings": [],
                           "changed": [], "preview": preview})
        (folder / f"{job_id}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))

    def test_the_review_follows_its_preview_to_apply_without_a_reload(self):
        _, headers, _ = self.post("/banks/new", "/banks/new", {"bank_id": "test-n", "purpose": "", "mission": "",
                                                                "start": ""})
        review, job_id = headers["Location"], f"{len(self.started):032x}"
        self.preview_job(job_id)
        status, _, html = self.request(review)
        self.assertEqual(status, 200)
        # console.js polls a running job shown this way and reloads the page when it ends
        self.assertIn(f'data-job="{job_id}"', html)
        self.assertIn(f'data-output="job-output-{job_id}"', html)
        self.assertNotIn("Open this page again", html)
        self.assertIn("Nothing is changed until you press Apply", html)
        self.assertIn("15 minutes", html)
        self.assertNotIn(">Apply</button>", html)
        self.preview_job(job_id, ["bank test-n: added to the list"])
        status, _, html = self.request(review)
        self.assertIn(">Apply</button>", html)
        self.assertIn("bank test-n: added to the list", html)
        self.assertIn("Nothing is changed until you press Apply", html)

    def test_the_preview_job_page_leads_back_to_its_review(self):
        _, headers, _ = self.post("/banks/new", "/banks/new", {"bank_id": "test-n", "purpose": "", "mission": "",
                                                                "start": ""})
        job_id = f"{len(self.started):032x}"
        self.preview_job(job_id, ["bank test-n: added to the list"])
        status, _, html = self.request(f"/jobs/{job_id}")
        self.assertEqual(status, 200)
        self.assertIn(f'href="{headers["Location"]}"', html)
        self.assertIn("Nothing is changed until you press Apply", html)
        record_path = next((self.runtime / "console").glob("banks-review-*.json"))
        record = json.loads(record_path.read_text())
        record_path.write_text(json.dumps({**record, "created": time.time() - banks_page.REVIEW_SECONDS - 1}))
        status, _, html = self.request(f"/jobs/{job_id}")
        self.assertNotIn(headers["Location"], html)  # an expired review cannot be applied

    def test_a_review_whose_preview_job_is_gone_says_so(self):
        _, headers, _ = self.post("/banks/new", "/banks/new", {"bank_id": "test-n", "purpose": "", "mission": "",
                                                                "start": ""})
        status, _, html = self.request(headers["Location"])  # the fake start left no job files
        self.assertEqual(status, 200)
        self.assertNotIn("is running", html)
        self.assertIn("preview the change again", html)

    def test_a_review_older_than_the_banks_is_not_applied(self):
        _, first, _ = self.post("/banks/new", "/banks/new", {"bank_id": "test-n", "purpose": "", "mission": "",
                                                              "start": ""})
        folder = Path(self.started[-1]["request"]["options"]["banks_file"]).parent
        _, second, _ = self.post("/banks/new", "/banks/new", {"bank_id": "test-d", "purpose": "", "mission": "",
                                                               "start": ""})
        (self.runtime / "banks.json").write_text(json.dumps(self.banks + [{"id": "test-d"}]))  # the second landed
        status, _, html = self.request(first["Location"])
        status, _, page = self.request(first["Location"] + "/apply", {"csrf": self.csrf(html)})
        self.assertEqual(status, 400)
        self.assertIn("The banks changed after this preview", page)
        self.assertEqual(len(self.started), 2)  # the two previews; no Apply
        self.assertFalse(folder.exists())

    def test_bad_review_ids(self):
        for review in ("../../banks", "x" * 32, "A" * 32):
            status, _, _ = self.request(f"/banks/review/{review}")
            self.assertIn(status, (400, 404), review)

    def test_expired_reviews_lose_their_files(self):
        self.post("/banks/new", "/banks/new", {"bank_id": "test-n", "purpose": "", "mission": "", "start": ""})
        folder = Path(self.started[-1]["request"]["options"]["banks_file"]).parent
        record_path = next((self.runtime / "console").glob("banks-review-*.json"))
        record = json.loads(record_path.read_text())
        record_path.write_text(json.dumps({**record, "created": time.time() - banks_page.REVIEW_SECONDS - 1}))
        self.post("/banks/new", "/banks/new", {"bank_id": "test-d", "purpose": "", "mission": "", "start": ""})
        self.assertFalse(record_path.exists())
        self.assertFalse(folder.exists())
        self.assertTrue(Path(self.started[-1]["request"]["options"]["banks_file"]).exists())

    def test_add_refuses_a_bad_id_at_the_field(self):
        status, _, html = self.post("/banks/new", "/banks/new", {"bank_id": "bad id!", "purpose": "", "mission": "",
                                                                  "start": ""})
        self.assertEqual(status, 400)
        self.assertIn('id="bank_id-error"', html)
        self.assertIn("invalid bank id", html)
        self.assertEqual(self.started, [])

    def test_the_editor_has_every_schema_key_grouped(self):
        status, _, html = self.request("/banks/edit/test-a")
        self.assertEqual(status, 200)
        for group in ("Missions", "Retain", "Observations", "Reflect", "Recall", "Knowledge pages and mental models",
                      "Directives", "Webhooks", "Security"):
            self.assertIn(f"<legend>{group}</legend>", html)
        for key in TEMPLATE_SCHEMA["$defs"]["BankTemplateConfig"]["properties"]:
            self.assertIn(f'id="bank.{key}"', html, key)
        self.assertIn("Steers what gets extracted during retain", html)  # the schema's description
        self.assertIn(">Decisions.\nAnd owners.</textarea>", html)  # a mission is a text area
        self.assertNotIn("notify-secret-path", html)  # webhook URLs are masked
        self.assertNotIn("header-secret-value", html)  # and so are header values
        status, _, html = self.request("/banks/edit/test-b")
        self.assertIn(">What B decided</textarea>", html)  # the mission line, as reflect_mission

    def test_an_unchanged_form_changes_nothing(self):
        for bank in self.banks:
            status, _, html = self.request(f"/banks/edit/{bank['id']}")
            fields = FormFields(html, "form").values
            status, _, page = self.request(f"/banks/edit/{bank['id']}", {**fields, "mode": "form"})
            self.assertEqual(status, 303, page)
            self.assertEqual(json.dumps(self.candidate(bank["id"]), sort_keys=True), json.dumps(bank, sort_keys=True))
            self.assertNotIn("remove_unlisted_items", self.started[-1]["request"]["options"])

    def test_an_edit_previews_with_removals_and_keeps_masked_values(self):
        status, _, html = self.request("/banks/edit/test-a")
        fields = FormFields(html, "form").values
        fields.update({"bank.retain_mission": "Decisions and owners.", "directives": "[]"})
        status, headers, page = self.request("/banks/edit/test-a", fields)
        self.assertEqual(status, 303, page)
        options = self.started[-1]["request"]["options"]
        self.assertEqual(options["remove_unlisted_items"], ["test-a"])
        entry = self.candidate("test-a")
        self.assertEqual(entry["template"]["bank"]["retain_mission"], "Decisions and owners.")
        self.assertEqual(entry["template"]["directives"], [])
        self.assertEqual(entry["webhooks"], self.banks[0]["webhooks"])
        self.assertEqual(entry["purpose"], "Team A")

    def test_the_name_is_set_changed_and_cleared_in_the_form_and_kept_by_raw_json(self):
        status, _, html = self.request("/banks/edit/test-a")
        self.assertIn('value="Team A \u2014 record"', html)
        fields = FormFields(html, "form").values
        status, _, page = self.request("/banks/edit/test-a", {**fields, "name": "Team A \u2014 product record"})
        self.assertEqual(status, 303, page)
        self.assertEqual(self.candidate("test-a")["name"], "Team A \u2014 product record")
        self.assertNotIn("remove_unlisted_items", self.started[-1]["request"]["options"])
        status, _, page = self.request("/banks/edit/test-a", {**fields, "name": ""})
        self.assertEqual(status, 303, page)
        self.assertNotIn("name", self.candidate("test-a"))  # cleared: out of the file; the live name is left as is
        status, _, page = self.request("/banks/edit/test-a", {**fields, "name": "Team\nA"})
        self.assertEqual(status, 400)
        self.assertIn("name must be one line", page)
        status, _, html = self.request("/banks/edit/test-a")
        status, _, page = self.request("/banks/edit/test-a", {**FormFields(html, "raw").values, "mode": "raw"})
        self.assertEqual(status, 303, page)
        self.assertEqual(self.candidate("test-a")["name"], "Team A \u2014 record")

    def test_add_refuses_a_bad_name_at_the_field(self):
        status, _, html = self.post("/banks/new", "/banks/new", {"bank_id": "test-n", "name": "A\x1bB", "start": ""})
        self.assertEqual(status, 400)
        self.assertIn("control characters", html)
        self.assertEqual(self.started, [])

    def test_a_changed_mission_keeps_both_places_equal(self):
        self.banks[1]["template"] = {"version": "1", "bank": {"reflect_mission": "What B decided"}}
        (self.runtime / "banks.json").write_text(json.dumps(self.banks))
        status, _, html = self.request("/banks/edit/test-b")
        fields = FormFields(html, "form").values
        status, _, page = self.request("/banks/edit/test-b", {**fields, "bank.reflect_mission": "What B owns"})
        self.assertEqual(status, 303, page)
        entry = self.candidate("test-b")
        self.assertEqual((entry["mission"], entry["template"]["bank"]["reflect_mission"]), ("What B owns",) * 2)

    def test_a_masked_value_with_nothing_behind_it_is_refused(self):
        status, _, html = self.request("/banks/edit/test-a")
        fields = FormFields(html, "form").values
        hooks = json.loads(fields["webhooks"])
        hooks[0]["http_config"]["headers"]["X-Other"] = bankfile.REDACTED
        status, _, page = self.request("/banks/edit/test-a", {**fields, "webhooks": json.dumps(hooks)})
        self.assertEqual(status, 400)
        self.assertIn("X-Other is masked but no value is stored", page)
        self.assertEqual(self.started, [])

    def test_raw_json_is_checked_against_the_schema_and_keeps_the_mission(self):
        status, _, html = self.post("/banks/edit/test-a", "/banks/edit/test-a", {
            "mode": "raw", "raw": json.dumps({"version": "1", "bank": {"no_such_key": 1}})})
        self.assertEqual(status, 400)
        self.assertIn("unknown key", html)
        self.assertEqual(self.started, [])
        status, _, html = self.request("/banks/edit/test-b")
        fields = FormFields(html, "raw").values
        status, _, page = self.request("/banks/edit/test-b", {**fields, "mode": "raw"})
        self.assertEqual(status, 303, page)
        self.assertEqual(self.candidate("test-b"), {"id": "test-b", "mission": "What B decided", "webhooks": [],
                                                    "template": {}})
        raw = json.dumps({"version": "1", "bank": {"reflect_mission": "What B owns"}})
        status, _, page = self.request("/banks/edit/test-b", {**fields, "mode": "raw", "raw": raw})
        self.assertEqual(status, 303, page)  # the mission line follows reflect_mission (they must agree)
        entry = self.candidate("test-b")
        self.assertEqual((entry["mission"], entry["template"]["bank"]["reflect_mission"]), ("What B owns",) * 2)

    def test_a_webhook_secret_is_replaced_through_a_secrets_file(self):
        status, _, html = self.request("/banks/edit/test-a")
        status, headers, page = self.request("/banks/edit/test-a", {
            "csrf": self.csrf(html), "mode": "secrets", "secret.SYNEDARA_WEBHOOK_SECRET_X": "a-new-signing-secret",
            "secret.SYNEDARA_TENANT_API_KEY": "not-from-this-page"})
        self.assertEqual(status, 303, page)
        options = self.started[-1]["request"]["options"]
        self.assertEqual(read_env(options["secrets_file"]), {"SYNEDARA_WEBHOOK_SECRET_X": "a-new-signing-secret"})
        self.assertEqual(stat.S_IMODE(os.stat(options["secrets_file"]).st_mode), 0o600)
        self.assertNotIn("a-new-signing-secret", json.dumps(self.started[-1]["request"]))

    def test_a_new_webhook_secret(self):
        status, _, html = self.request("/banks/edit/test-a")
        status, _, page = self.request("/banks/edit/test-a", {"csrf": self.csrf(html), "mode": "secrets",
                                                              "new_secret_name": "SYNEDARA_TENANT_API_KEY",
                                                              "new_secret_value": "x"})
        self.assertEqual(status, 400)
        self.assertIn('id="new_secret_name-error"', page)
        status, _, page = self.request("/banks/edit/test-a", {"csrf": self.csrf(html), "mode": "secrets",
                                                              "new_secret_name": "SYNEDARA_WEBHOOK_SECRET_Y",
                                                              "new_secret_value": "another-secret"})
        self.assertEqual(status, 303, page)
        self.assertEqual(read_env(self.started[-1]["request"]["options"]["secrets_file"]),
                         {"SYNEDARA_WEBHOOK_SECRET_Y": "another-secret"})
        status, _, page = self.request("/banks/edit/test-a", {"csrf": self.csrf(html), "mode": "secrets"})
        self.assertEqual(status, 400)
        self.assertIn('href="#secret.SYNEDARA_WEBHOOK_SECRET_X"', page)  # the error summary links to the field

    def test_unlist_and_the_default_bank(self):
        status, _, html = self.post("/banks/edit/test-b/unlist", "/banks/edit/test-b", {})
        self.assertEqual(status, 200)
        self.assertIn("keeps its data", html)
        status, _, _ = self.request("/banks/edit/test-b/unlist/apply", {"csrf": self.csrf(html)})
        self.assertEqual(status, 303)
        self.assertEqual(self.started[-1]["request"], {"command": ["configure"], "options": {"remove_bank": ["test-b"]}})
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_ACCESS": "online",
                                                  "SYNEDARA_MCP_DEFAULT_BANK": "test-b"})
        status, _, html = self.post("/banks/edit/test-b/unlist", "/banks/edit/test-b", {})
        self.assertEqual(status, 400)
        self.assertIn("default bank for web assistants", html)

    def test_delete_needs_the_id_typed(self):
        status, _, html = self.post("/banks/edit/test-b/delete", "/banks/edit/test-b", {"confirm_id": "test-a"})
        self.assertEqual(status, 400)
        self.assertIn('id="confirm_id-error"', html)
        self.assertIn("ALL its memories", html)
        self.assertEqual(self.started, [])
        status, headers, _ = self.post("/banks/edit/test-b/delete", "/banks/edit/test-b", {"confirm_id": "test-b"})
        self.assertEqual(status, 303)
        request = self.started[-1]["request"]
        self.assertEqual(request["command"], ["bank", "delete"])
        self.assertEqual(request["options"], {"bank_id": "test-b", "confirm_id": "test-b"})
        self.assertEqual(request["confirm"], ["bank-delete"])

    def test_drift_is_kept_or_reverted_after_a_confirmation(self):
        (self.runtime / "last-check.json").write_text(json.dumps({"time": "t", "failed": True, "findings": [
            {"level": "INFO", "message": "bank test-a: directives not in the banks file (kept): added-in-ui"}]}))
        status, _, html = self.request("/banks/edit/test-a")
        self.assertIn("added-in-ui", html)
        status, _, page = self.request("/banks/edit/test-a/keep", {"csrf": self.csrf(html)})
        self.assertEqual(status, 200)
        self.assertIn("added-in-ui", page)
        self.assertEqual(self.started, [])  # nothing runs before the confirmation
        request = json.loads(__import__("html").unescape(
            __import__("re").search(r'name="request" value="([^"]+)"', page).group(1)))
        self.assertEqual(request, {"command": ["bank", "adopt"], "options": {"bank_id": "test-a"}, "confirm": []})
        status, headers, _ = self.request("/banks/edit/test-a/revert", {"csrf": self.csrf(html)})
        self.assertEqual(status, 303)
        self.assertTrue(headers["Location"].startswith("/banks/review/"))
        preview = self.started[-1]["request"]["options"]
        self.assertEqual((preview["preview"], preview["remove_unlisted_items"]), (True, ["test-a"]))
        self.assertEqual(json.loads(Path(preview["banks_file"]).read_text()), self.banks)

    def test_the_engine_down_is_said_on_the_page(self):
        (self.runtime / "console" / "bank-schema.json").unlink(missing_ok=True)
        self.engine.close()
        status, _, html = self.request("/banks/edit/test-a")
        self.assertEqual(status, 503)
        self.assertIn("is the engine running?", html)
        status, _, html = self.request("/banks")
        self.assertEqual(status, 200)  # the list still shows, with unknown counts

    def test_items_that_are_not_objects_are_refused(self):
        status, _, html = self.post("/banks/edit/test-a", "/banks/edit/test-a", {
            "mode": "raw", "raw": json.dumps({"version": "1", "mental_models": ["not an object"]})})
        self.assertEqual(status, 400)
        self.assertEqual(self.started, [])

    def test_crafted_secrets_are_refused(self):
        status, _, html = self.request("/banks/edit/test-a")
        for fields, error in (({"new_secret_name": "SYNEDARA_WEBHOOK_SECRET_X=a\nSYNEDARA_TENANT_API_KEY",
                                "new_secret_value": "evil"}, "new_secret_name"),
                              ({"secret.SYNEDARA_WEBHOOK_SECRET_X": "two\nlines"}, "secret.SYNEDARA_WEBHOOK_SECRET_X"),
                              ({"new_secret_name": "SYNEDARA_WEBHOOK_SECRET_Y", "new_secret_value": "a\rb"},
                               "new_secret_value")):
            status, _, page = self.request("/banks/edit/test-a", {"csrf": self.csrf(html), "mode": "secrets", **fields})
            self.assertEqual(status, 400, fields)
            self.assertIn(f'id="{error}-error"', page)
        self.assertEqual(self.started, [])

    def test_the_review_is_of_the_banks_its_candidate_was_built_from(self):
        built = banks_page.check_add
        other = self.banks + [{"id": "test-z"}]

        def build_then_another_apply_lands(form, install):
            outcome = built(form, install)
            (self.runtime / "banks.json").write_text(json.dumps(other))
            return outcome
        with mock.patch.object(banks_page, "check_add", side_effect=build_then_another_apply_lands):
            _, headers, _ = self.post("/banks/new", "/banks/new", {"bank_id": "test-n", "purpose": "", "mission": "",
                                                                    "start": ""})
        status, _, html = self.request(headers["Location"])
        status, _, page = self.request(headers["Location"] + "/apply", {"csrf": self.csrf(html)})
        self.assertEqual(status, 400)  # the candidate lacks test-z; applying it would undo that change
        self.assertIn("The banks changed after this preview", page)

    def test_a_sweep_never_takes_inputs_in_use(self):
        self.sweep_on_start = True
        _, headers, _ = self.post("/banks/new", "/banks/new", {"bank_id": "test-n", "purpose": "", "mission": "",
                                                                "start": ""})
        status, _, html = self.request(headers["Location"])
        status, _, _ = self.request(headers["Location"] + "/apply", {"csrf": self.csrf(html)})
        self.assertEqual(status, 303)
        self.assertTrue(Path(self.started[-1]["request"]["options"]["banks_file"]).exists())

    def test_a_cleared_field_is_reset_live(self):
        status, _, html = self.request("/banks/edit/test-a")
        self.assertIn("not set in the banks file", html)
        self.assertIn("the engine's default applies", html)
        fields = FormFields(html, "form").values
        status, _, page = self.request("/banks/edit/test-a", {**fields, "bank.enable_observations": ""})
        self.assertEqual(status, 303, page)
        self.assertEqual(self.started[-1]["request"]["options"]["remove_unlisted_items"], ["test-a"])
        self.assertNotIn("enable_observations", self.candidate("test-a")["template"]["bank"])

    def test_a_bank_named_like_a_page(self):
        (self.runtime / "banks.json").write_text(json.dumps(self.banks + [{"id": "new"}, {"id": "review"}]))
        for bank in ("new", "review"):
            self.engine.banks[bank] = {"config": {}}
            status, _, html = self.request(f"/banks/edit/{bank}")
            self.assertEqual(status, 200, bank)
            self.assertIn(f"<h1>Bank {bank}</h1>", html)


class SchemaCacheTest(unittest.TestCase):
    def test_the_schema_is_kept_for_the_image_the_engine_runs(self):
        from synedara_cli.settings import Install
        from .support import runtime_dir
        with runtime_dir() as tmp:
            install = Install(tmp)
            install.save_state(engine_image="engine@running")
            found = {"$defs": {"BankTemplateConfig": {"properties": {}}}}
            pins = install.pins()
            with mock.patch.object(banks_page.Api, "for_install") as api:
                api.return_value.bank_template_schema.return_value = found
                self.assertEqual(banks_page.schema(install), found)
                new_pin = {**pins, "SYNEDARA_ENGINE_IMAGE_PIN": "engine@new"}
                with mock.patch.object(Install, "pins", return_value=new_pin):
                    self.assertEqual(banks_page.schema(install), found)  # a new pin waits for the upgrade
                self.assertEqual(api.call_count, 1)
                install.save_state(engine_image="engine@new")  # upgraded: the new engine's schema
                banks_page.schema(install)
                self.assertEqual(api.call_count, 2)


if __name__ == "__main__":
    unittest.main()
