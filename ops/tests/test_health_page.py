"""The Console's home page (guide Phase 7.10): services and versions, the last check and guard with their
findings, running them, accepting bank differences, the schedule, and stopping or starting the stack."""
import html
import json
import re
from datetime import datetime
from pathlib import Path
from unittest import mock

from synedara_cli.util import SynedaraError, read_env, write_env
from synedara_console import health_page

from .test_console import ConsoleHarness

SERVICES = [{"Name": "synedara-engine", "State": "running", "Health": "healthy"},
            {"Name": "synedara-gateway", "State": "running", "Health": ""},
            {"Name": "synedara-embeddings", "State": "exited", "Health": ""}]
DIFF = "bank test-a: bank.retain_mission: file \"from the file\", live \"edited\""
OTHER = "bank test-b: directive 'x': missing live (created)"
HOOK = "https://hooks.slack.com/services/T000/B000/abcdefghijklmnop"


class HealthPageTest(ConsoleHarness):
    def setUp(self):
        super().setUp()
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_CONSOLE_PORT": str(self.port)})
        self.started = []
        patcher = mock.patch.object(health_page.jobs, "start", side_effect=self.record)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (("services", SERVICES), ("engine_version", "1.1.0")):
            patcher = mock.patch.object(health_page, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.runtime / "last-check.json").write_text(json.dumps({
            "time": "2026-10-31T04:00:05+00:00", "failed": True, "findings": [
                {"level": "FAIL", "message": DIFF + " (apply with ...)"}, {"level": "WARNING", "message": "quota low"},
                {"level": "INFO", "message": OTHER + " (accepted)"}, {"level": "OK", "message": "engine healthy"}],
            "differences": [{"line": DIFF, "accepted": False}, {"line": OTHER, "accepted": True}]}))
        (self.runtime / "last-guard.json").write_text(json.dumps({
            "time": "2026-10-31T03:30:02+00:00", "failed": False, "findings": [{"level": "OK", "message": "no findings"}]}))
        self.set_up_account()

    def record(self, install, request, user, cleanup=()):
        entry = {"request": request, "cleanup": [str(c) for c in cleanup]}
        if request["options"].get("accept_diff"):
            entry["accepted"] = Path(request["options"]["accept_diff"]).read_text()
        self.started.append(entry)
        return f"{len(self.started):032x}"

    def post(self, path, fields):
        status, _, page = self.request("/")
        return self.request(path, {"csrf": self.csrf(page), **fields})

    def test_the_page(self):
        status, _, page = self.request("/")
        self.assertEqual(status, 200)
        for text in ("synedara-engine", "healthy", "exited", "1.1.0", "test-a", "test-b",
                     "2026-10-31T04:00:05+00:00", "2026-10-31T03:30:02+00:00", "quota low", "engine healthy"):
            self.assertIn(text, page)
        check = page[page.index("Last check"):page.index("Last guard")]
        self.assertLess(check.index("Fail"), check.index("Warning"))
        self.assertLess(check.index("Warning"), check.index("Information"))
        self.assertIn("<title>Overview", page)

    def test_odd_answers_never_break_the_page(self):
        health_page.services.side_effect = ValueError("not JSON")
        health_page.engine_version.side_effect = KeyError("SYNEDARA_TENANT_API_KEY")
        status, _, page = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("Services not read", page)
        self.assertIn("not reachable", page)
        self.assertEqual(health_page.parse_ps('[{"Name": "a", "State": "running"}]'), [{"Name": "a", "State": "running"}])
        self.assertEqual(health_page.parse_ps('{"Name": "a"}\n{"Name": "b"}\n'), [{"Name": "a"}, {"Name": "b"}])

    def test_never_run_and_a_down_engine(self):
        (self.runtime / "last-guard.json").unlink()
        health_page.engine_version.side_effect = SynedaraError("connection refused")
        status, _, page = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("not run yet", page)
        self.assertIn("connection refused", page)

    def test_run_check_and_guard(self):
        for action, command in (("run-check", ["check"]), ("run-guard", ["guard"])):
            status, headers, _ = self.post(f"/health/{action}", {})
            self.assertEqual(status, 303)
            self.assertEqual(self.started[-1]["request"], {"command": command, "options": {}})

    def test_differences_are_accepted_line_by_line(self):
        status, _, page = self.request("/")
        boxes = dict(re.findall(r'<input type="checkbox" id="(accept-[0-9a-f]+)" name="[^"]+" value="yes"( checked)?',
                                page))
        self.assertEqual(sorted(v for v in boxes.values()), ["", " checked"])  # the accepted one is ticked
        fields = {name: "yes" for name in boxes}  # tick both
        status, _, _ = self.post("/health/accept", fields)
        self.assertEqual(status, 303)
        started = self.started[-1]
        self.assertEqual(started["request"]["command"], ["check"])
        self.assertEqual(started["accepted"], DIFF + "\n" + OTHER + "\n")  # exactly as check --accept-diff takes it
        self.assertEqual(started["cleanup"], [started["request"]["options"]["accept_diff"]])
        status, _, _ = self.post("/health/accept", {})
        self.assertEqual(self.started[-1]["accepted"], "")  # none ticked: none accepted

    def test_the_schedule(self):
        status, _, page = self.request("/")
        self.assertIn("off", page)
        self.assertIn("30 3 * * *", page)
        next_guard = health_page.cron.next_runs("30 3 * * *", datetime.now(), 1)[0]
        self.assertIn(next_guard.strftime("%Y-%m-%d %H:%M"), page)
        status, _, page = self.post("/health/schedule", {"guard": "99 3 * * *", "check": "0 4 * * *",
                                                         "nightly": "0 3 * * *", "window": "120",
                                                         "watch": "*/5 * * * *"})
        self.assertEqual(status, 400)
        self.assertIn('id="guard-error"', page)
        status, _, page = self.post("/health/schedule", {"guard": "45 2 * * *", "check": "0 4 * * *",
                                                         "nightly": "0 3 * * *", "window": "120",
                                                         "watch": "*/5 * * * *"})
        self.assertEqual(status, 200, page)  # a confirmation first: configure starts a stopped stack
        self.assertIn("starts the stack", page)
        self.assertEqual(self.confirmed(page), {"command": ["configure"], "options": {
            "set": ["SYNEDARA_SCHEDULE_GUARD=45 2 * * *"], "leave_bank_diff": True}, "confirm": []})
        for action, command in (("schedule-on", ["schedule", "install"]), ("schedule-off", ["schedule", "remove"])):
            status, _, page = self.post(f"/health/{action}", {})
            self.assertEqual(self.confirmed(page)["command"], command)
        self.assertIn("crontab", page)
        self.assertEqual(self.started, [])
        status, _, page = self.request("/")
        self.assertIn("UTC", page[page.index('id="nightly"') - 300:page.index('id="nightly"')])  # the engine's clock

    def test_the_watch_is_in_the_schedule(self):
        status, _, page = self.request("/")
        self.assertIn('id="watch"', page)
        self.assertIn("*/5 * * * *", page)
        self.assertIn("LLM watch:", page)
        status, _, page = self.post("/health/schedule", {"guard": "30 3 * * *", "check": "0 4 * * *",
                                                         "nightly": "0 3 * * *", "window": "120", "watch": "*/2 * * * *"})
        self.assertEqual(self.confirmed(page)["options"]["set"], ["SYNEDARA_SCHEDULE_WATCH=*/2 * * * *"])
        status, _, page = self.post("/health/schedule", {"guard": "30 3 * * *", "check": "0 4 * * *",
                                                         "nightly": "0 3 * * *", "window": "120", "watch": "often"})
        self.assertEqual(status, 400)
        self.assertIn('id="watch-error"', page)

    def write_alerts(self, **extra):
        (self.runtime / "alerts.json").write_text(json.dumps({
            "last_run": "2026-11-26T10:05:00+00:00", "outbox": [], "alerts": {"openai-codex/gpt-x": {
                "member": "openai-codex/gpt-x", "provider": "openai-codex", "model": "gpt-x", "role": "primary",
                "reason": "calls", "kind": "auth", "title": "the primary LLM fails; calls go to the failover members",
                "error": "refresh_token_invalidated <b>", "fix": "Renew the Codex login: upload auth.json on the AI page",
                "since": "2026-11-26T09:58:00+00:00", "last_seen": "2026-11-26T10:01:00+00:00"}}, **extra}))

    def set_hook(self):
        secrets = read_env(self.runtime / "secrets.env")
        write_env(self.runtime / "secrets.env", {**secrets, "SYNEDARA_ALERT_SLACK_WEBHOOK": HOOK})

    def test_open_alerts_show_as_a_banner(self):
        from synedara_cli import alerts
        self.set_hook()
        self.write_alerts(delivery={"time": "2026-11-26T10:05:00+00:00", "ok": False, "error": "HTTP 404: no_service",
                                    "hook": alerts.hook_id(HOOK)}, error="docker logs failed: daemon down")
        status, _, page = self.request("/")
        banner = page[page.index('role="alert"'):]
        for text in ("openai-codex/gpt-x", "calls go to the failover members", "login or token",
                     "upload auth.json on the AI page", "2026-11-26T09:58:00+00:00", "no_service", "daemon down"):
            self.assertIn(text, banner)
        self.assertIn("&lt;b&gt;", banner)  # error texts are escaped
        self.assertLess(page.index('role="alert"'), page.index("<h2>Services</h2>"))
        self.assertNotIn("No Slack webhook is set", banner)

    def test_the_banner_says_when_alerts_reach_no_slack(self):
        self.write_alerts(delivery={"time": "2026-11-26T10:05:00+00:00", "ok": False, "error": "HTTP 404: no_service",
                                    "hook": "0123456789ab"})
        status, _, page = self.request("/")
        banner = page[page.index('role="alert"'):page.index("<h2>Services</h2>")]
        self.assertIn("No Slack webhook is set: these alerts are shown only here", banner)
        self.assertNotIn("no_service", banner)  # a failure of a webhook removed since is not shown

    def test_no_alert_and_the_slack_webhook_state(self):
        self.write_alerts(alerts={})
        status, _, page = self.request("/")
        self.assertNotIn("<h2>LLM alerts open</h2>", page)
        self.assertIn("No LLM alert is open", page)
        self.assertIn("2026-11-26T10:05:00+00:00", page)
        self.assertIn("Slack webhook: <strong>not set</strong>", page)
        self.assertIn("only on this page", page)
        secrets = read_env(self.runtime / "secrets.env")
        write_env(self.runtime / "secrets.env", {**secrets, "SYNEDARA_ALERT_SLACK_WEBHOOK": HOOK})
        status, _, page = self.request("/")
        self.assertIn("Slack webhook: <strong>set</strong>", page)
        self.assertNotIn(HOOK, page)

    def test_the_webhook_is_saved_through_a_private_file(self):
        status, _, page = self.post("/health/slack", {"webhook": "https://example.test/x"})
        self.assertEqual(status, 400)
        self.assertIn('id="webhook-error"', page)
        self.assertNotIn("https://example.test/x", page)  # a typed URL is never sent back
        self.assertEqual(self.started, [])
        captured = {}
        original = self.record

        def record(install, request, user, cleanup=()):
            path = Path(request["options"]["webhook_file"])
            captured.update(text=path.read_text(), mode=path.stat().st_mode & 0o777)
            return original(install, request, user, cleanup)
        health_page.jobs.start.side_effect = record
        status, _, _ = self.post("/health/slack", {"webhook": HOOK})
        self.assertEqual(status, 303)
        started = self.started[-1]
        self.assertEqual(started["request"]["command"], ["alerts", "slack"])
        self.assertEqual(captured, {"text": HOOK + "\n", "mode": 0o600})
        self.assertEqual(started["cleanup"], [started["request"]["options"]["webhook_file"]])

    def test_remove_and_test_the_webhook(self):
        status, _, page = self.post("/health/slack-remove", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.confirmed(page)["command"], ["alerts", "slack"])
        self.assertEqual(self.confirmed(page)["options"], {"clear": True})
        self.assertEqual(self.started, [])
        status, _, _ = self.post("/health/slack-test", {})
        self.assertEqual(status, 303)
        self.assertEqual(self.started[-1]["request"], {"command": ["alerts", "test"], "options": {}})

    def confirmed(self, page):
        return json.loads(html.unescape(re.search(r'name="request" value="([^"]+)"', page).group(1)))

    def test_stop_and_start_after_a_confirmation(self):
        for action, command in (("stop", ["down"]), ("start", ["up"])):
            status, _, page = self.post(f"/health/{action}", {})
            self.assertEqual(status, 200)
            self.assertIn("keeps running", page)
            request = json.loads(html.unescape(re.search(r'name="request" value="([^"]+)"', page).group(1)))
            self.assertEqual(request["command"], command)
        self.assertEqual(self.started, [])  # nothing until confirmed
