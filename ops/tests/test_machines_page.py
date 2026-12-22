"""The Machines page (guide Phase 7.9): connect a machine through a background enrollment with its routing, see
the enrollment's state, and the list of machines with their versions."""
import json
import os
import re
import stat
from pathlib import Path
from unittest import mock

from synedara_cli import enroll
from synedara_cli.operations import plugin_version
from synedara_cli.util import SynedaraError, read_env, write_env
from synedara_console import machines_page

from .test_console import ConsoleHarness

REGISTRY = {"laptop": {"host": "laptop", "agents": ["claude-code", "codex"], "plugin_version": plugin_version(),
                       "peer": "192.0.2.7", "enrolled_at": "2026-10-01T10:00:00+00:00",
                       "last_seen": "2026-10-30T09:00:00+00:00", "running_version": plugin_version()},
            "old-box": {"host": "old-box", "agents": ["claude-code"], "plugin_version": "0.0.1", "peer": "192.0.2.8",
                        "enrolled_at": "2026-09-01T10:00:00+00:00"}}
CONNECT = {"bank": "test-a", "minutes": "10", "agent-claude-code": "yes", "agent-codex": "yes",
           "map": "~/work/b = test-b\n~/work/a=test-a", "tags": "team, {hostname}", "opt_in": "~/work", "opt_in_only": "yes"}


class MachinesPageTest(ConsoleHarness):
    def setUp(self):
        super().setUp()
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_LAN_URL": "http://memory.synedara.test:8750",
                                                  "SYNEDARA_CONSOLE_PORT": str(self.port)})
        self.started, self.cancelled, self.states = [], [], {}
        for name, effect in (("start", self.record), ("cancel", lambda install, job_id: self.cancelled.append(job_id)),
                             ("status", self.status)):
            patcher = mock.patch.object(machines_page.jobs, name, side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(machines_page.clients, "refresh", return_value=json.loads(json.dumps(REGISTRY)))
        self.refresh = patcher.start()
        self.addCleanup(patcher.stop)
        self.set_up_account()

    def record(self, install, request, user, cleanup=()):
        options = request["options"]
        entry = {"request": request, "cleanup": [str(c) for c in cleanup]}
        if options.get("code_file"):
            entry["code"] = Path(options["code_file"]).read_text()
            entry["routing"] = json.loads(Path(options["routing_file"]).read_text())
            entry["mode"] = stat.S_IMODE(os.stat(options["code_file"]).st_mode)
        self.started.append(entry)
        job_id = f"{len(self.started):032x}"
        self.states[job_id] = {"id": job_id, "status": "running", "command": request["command"], "result": None,
                               "events": [], "count": 0, "request": {k: v for k, v in request.items() if k != "options"}}
        return job_id

    def status(self, install, job_id, after=0):
        return self.states.get(job_id)

    def post(self, path, fields):
        status, _, page = self.request("/machines")
        return self.request(path, {"csrf": self.csrf(page), **fields})

    def form(self, fields):
        """agents as several values of one field."""
        import urllib.parse
        return urllib.parse.urlencode(fields, doseq=True).encode()

    def connect(self, fields=CONNECT):
        import urllib.request
        status, _, page = self.request("/machines")
        data = self.form({"csrf": self.csrf(page), **fields})
        req = urllib.request.Request(f"{self.scheme}://127.0.0.1:{self.port}/machines/connect", data=data)
        try:
            with self.opener.open(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, dict(e.headers), e.read().decode()

    def test_the_list(self):
        status, _, page = self.request("/machines")
        self.assertEqual(status, 200)
        for text in ("laptop", "claude-code, codex", "2026-10-30T09:00:00+00:00", "old-box", "0.0.1", "never seen"):
            self.assertIn(text, page)
        self.assertIn(f"differs from {plugin_version()}", page)  # old-box is marked
        self.assertEqual(page.count("differs from"), 1)
        self.assertEqual(self.refresh.call_args.kwargs.get("write"), False)  # a page view never writes the registry
        self.assertIn('href="/machines"', page)
        self.refresh.side_effect = SynedaraError("cannot read the gateway access log (docker logs exit 1: denied)")
        with mock.patch.object(machines_page.clients, "load", return_value=REGISTRY):
            status, _, page = self.request("/machines")
        self.assertEqual(status, 200)
        self.assertIn("cannot read the gateway access log", page)
        self.assertIn("laptop", page)  # the registry as recorded

    def test_an_unconfirmed_machine_is_not_shown_as_connected(self):
        status, _, page = self.request("/machines")
        self.assertIn('<th scope="col">Status</th>', page)
        rows = {name: page[page.index(f'<th scope="row">{name}</th>'):].split("</tr>", 1)[0]
                for name in ("laptop", "old-box")}
        self.assertIn("connected", rows["laptop"])  # seen after it enrolled
        self.assertNotIn("not confirmed", rows["laptop"])
        self.assertIn("enrolled, not confirmed", rows["old-box"])  # never reported a finished install

    def test_the_address_comes_first(self):
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {k: v for k, v in settings.items() if k != "SYNEDARA_LAN_URL"})
        status, _, page = self.request("/machines")
        self.assertIn('id="lan_url"', page)
        self.assertNotIn('action="/machines/connect"', page)
        status, _, page = self.post("/machines/address", {"lan_url": "not a url"})
        self.assertEqual(status, 400)
        self.assertIn('id="lan_url-error"', page)
        status, headers, _ = self.post("/machines/address", {"lan_url": "http://memory.synedara.test:8750"})
        self.assertEqual(status, 303)
        self.assertEqual(self.started[-1]["request"], {"command": ["configure"], "options": {
            "set": ["SYNEDARA_LAN_URL=http://memory.synedara.test:8750"], "leave_bank_diff": True}})

    def test_connect_runs_an_enrollment_in_the_background(self):
        status, headers, page = self.connect()
        self.assertEqual(status, 303, page)
        started = self.started[-1]
        options = started["request"]["options"]
        self.assertEqual((started["request"]["command"], options["bank"], options["minutes"]),
                         (["client", "enroll"], "test-a", "10"))
        self.assertRegex(started["code"], enroll.CODE)
        self.assertEqual(started["mode"], 0o600)
        self.assertEqual(started["routing"], {"mapPathToBank": {"~/work/b": "test-b", "~/work/a": "test-a"},
                                              "retainTags": ["team", "{hostname}"], "optInPaths": ["~/work"],
                                              "optInOnly": True})
        self.assertEqual(started["cleanup"], [str(Path(options["code_file"]).parent)])
        self.assertNotIn(started["code"], json.dumps(started["request"]))  # never in the job's request
        status, _, page = self.request(headers["Location"])
        self.assertIn("Waiting", page)
        command = ("curl -fsS http://memory.synedara.test:8750/synedara/synedara-client -o synedara-client &amp;&amp; "
                   "python3 synedara-client connect --server http://memory.synedara.test:8750 --enroll-port "
                   f"{read_env(self.runtime / 'settings.env').get('SYNEDARA_ENROLL_PORT', '8753')} --code {started['code']} "
                   "--agents claude-code,codex")
        self.assertIn(command, page)
        self.assertIn('data-copy="enroll-command"', page)
        self.assertNotIn("--map-path", page)  # the routing travels with the credentials
        status, _, page = self.connect()
        self.assertEqual(status, 400)  # one enrollment at a time: its port is taken
        self.assertIn("already open", page)

    def test_the_enrollment_states_and_cancel(self):
        status, headers, _ = self.connect()
        job_id = headers["Location"].rsplit("/", 1)[1]
        code = self.started[-1]["code"]
        status, _, page = self.request(f"/machines/enroll/{job_id}")
        status, _, _ = self.request(f"/machines/enroll/{job_id}/cancel", {"csrf": self.csrf(page)})
        self.assertEqual(status, 303)
        self.assertEqual(self.cancelled, [job_id])
        for state, result, cancelled, text in (
                ("interrupted", None, True, "Cancelled"),
                ("failed", {"error": "enrollment closed: expired"}, False, "Expired"),
                ("failed", {"error": "enrollment closed: too many wrong codes (last from 192.0.2.9)"}, False,
                 "too many wrong codes"),
                ("ok", {"outcome": "ok"}, False, "once its install reports back")):
            self.states[job_id] = {**self.states[job_id], "status": state, "result": result, "cancelled": cancelled}
            status, _, page = self.request(f"/machines/enroll/{job_id}")
            self.assertIn(text, page, state)
            self.assertNotIn(code, page)  # a code that no longer works is not shown

    def test_only_an_enrollment_can_be_cancelled_here(self):
        install_job = "e" * 32
        self.states[install_job] = {"id": install_job, "status": "running", "command": ["install"], "result": None}
        status, _, page = self.post(f"/machines/enroll/{install_job}/cancel", {})
        self.assertEqual(status, 404)
        self.assertEqual(self.cancelled, [])

    def test_opt_in_only_follows_the_box(self):
        status, _, page = self.connect({**CONNECT, "opt_in_only": ""})
        self.assertEqual(status, 303, page)
        self.assertIs(self.started[-1]["routing"]["optInOnly"], False)  # paths given, the box unticked: off
        self.cancelled.clear()
        self.states.clear()
        status, _, page = self.connect({**CONNECT, "map": "", "opt_in": "", "opt_in_only": "yes"})
        self.assertEqual(status, 400)  # memory would be off everywhere on the machine
        self.assertIn('id="opt_in-error"', page)

    def test_a_failed_start_and_the_address_once_set(self):
        with mock.patch.object(machines_page.jobs, "start", side_effect=SynedaraError("cannot start the job: x")):
            status, _, page = self.connect()
        self.assertEqual(status, 503)
        self.assertIn("cannot start the job", page)
        status, headers, _ = self.post("/machines/address", {"lan_url": "http://other.synedara.test:8750"})
        self.assertEqual((status, headers.get("Location")), (303, "/machines"))  # set already: nothing started
        self.assertEqual(self.started, [])

    def test_ended_enrollments_are_forgotten(self):
        status, headers, _ = self.connect()
        job_id = headers["Location"].rsplit("/", 1)[1]
        del self.states[job_id]  # the job's files are gone (30 days)
        machines_page.open_enrollment(self.install)
        self.assertFalse((self.runtime / "console" / "enrollments" / f"{job_id}.json").exists())

    def test_all_agents_is_the_default_and_the_first_choice(self):
        status, _, page = self.request("/machines")
        self.assertEqual(status, 200)
        self.assertRegex(page, r'id="agent-all" name="agent-all" value="yes"[^>]* checked')
        self.assertLess(page.index('id="agent-all"'), page.index('id="agent-claude-code"'))
        self.assertIn("All agents on the machine (detected there)", page)
        self.assertNotRegex(page, r'id="agent-claude-code" name="agent-claude-code" value="yes"[^>]* checked')
        self.assertIn("python3 synedara-client update", page)  # how a tool installed later gets connected

    def test_all_agents_issues_agents_all(self):
        fields = {k: v for k, v in CONNECT.items() if not k.startswith("agent-")}
        status, headers, page = self.connect({**fields, "agent-all": "yes"})
        self.assertEqual(status, 303, page)
        status, _, page = self.request(headers["Location"])
        self.assertIn(f"--code {self.started[-1]['code']} --agents all", page)
        self.assertIn("python3 synedara-client update", page)

    def test_all_and_specific_agents_are_exclusive(self):
        status, _, page = self.connect({**CONNECT, "agent-all": "yes"})
        self.assertEqual(status, 400, page)
        self.assertIn('id="agents-error"', page)
        self.assertIn("either all agents or specific ones", page)
        self.assertRegex(page, r'id="agent-all" name="agent-all" value="yes"[^>]* checked')  # the choice is kept
        self.assertEqual(self.started, [])

    def test_connect_values_are_checked_at_the_field(self):
        cases = (({"map": "~/work without a bank"}, "map", "PATH=BANK"),
                 ({"map": "~/work=test-z"}, "map", "not one of the configured banks"),
                 ({"agent-claude-code": "", "agent-codex": "", "agent-no-such-agent": "yes"}, "agents",
                  "at least one agent"),  # only the client's own agents count
                 ({"minutes": "999"}, "minutes", "10, 30 or 60"),
                 ({"bank": "test-z"}, "bank", "not one of the configured banks"))
        for change, field, text in cases:
            with self.subTest(text):
                status, _, page = self.connect({**CONNECT, **change})
                self.assertEqual(status, 400, page)
                self.assertIn(f'id="{field}-error"', page)
                self.assertIn(text, page)
        self.assertEqual(self.started, [])
