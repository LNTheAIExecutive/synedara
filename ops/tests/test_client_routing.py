"""Client routing and plugin settings (guide 6.5): connect options, host tag, bank checks against the server,
server defaults delivered at enrollment, autoInject at ai=off, `synedara-client set`, adopting a machine."""
import contextlib
import io
import json
import socket
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli import enroll

from .support import PLUGIN_VERSION, TOKEN, runtime_dir, write_settings
from .test_client_rollout import ClientHarness

HOST = socket.gethostname().split(".")[0]


class RoutingTest(ClientHarness):
    def setUp(self):
        super().setUp()
        self.engine.banks["test-b"] = {"config": {}}
        self.engine.banks["test-c"] = {"config": {}}

    def payload(self, **extra):
        return {"api_url": self.server, "token": TOKEN, "plugin_version": PLUGIN_VERSION, "bank": "test-a",
                "page_trigger_cron": "0 3 * * *", "survey_refresh_commits": 0, "ai": "off", **extra}

    def connect_with(self, *options, payload=None):
        box, thread = self.enrollment(payload or self.payload())
        outcome = self.run_client("connect", "--server", self.server, "--code", "AAAAA-BBBBB-CCCCC-DDDDD",
                                  "--enroll-port", str(box["port"]), "--agents", "claude-code", *options)
        thread.join(5)
        return outcome

    def config(self):
        return json.loads((self.home / ".hindsight" / "coding-agent.json").read_text())

    def test_connect_with_routing(self):
        settings = Path(self.tmp.name, "client.json")
        settings.write_text(json.dumps({"mapPathToBank": {"~/work/b": "test-b"}, "retainTags": ["env:work"]}))
        code, out, err = self.connect_with("--map-path", "~/work/c=test-c", "--tag", "host:{hostname}",
                                           "--opt-in-path", "~/work", "--client-settings", str(settings))
        self.assertEqual(code, 0, err)
        config = self.config()
        self.assertEqual(config["mapPathToBank"], {"~/work/b": "test-b", "~/work/c": "test-c"})
        self.assertEqual(config["retainTags"], ["env:work", f"host:{HOST}"])
        self.assertEqual(config["optInPaths"], ["~/work"])
        self.assertIs(config["optInOnly"], True)
        self.assertEqual(config["surveyRefreshCommits"], 0)   # server default, delivered at enrollment
        self.assertEqual(config["autoInject"], "none")        # ai=off
        self.assertNotIn("autoReflect", config)
        self.assertEqual(config["bankId"], "test-a")
        # the installer found the routing already in place
        self.assertEqual(json.loads(self.log.read_text())[0]["config"]["mapPathToBank"], config["mapPathToBank"])

    def test_ai_on_leaves_auto_inject_alone(self):
        self.assertEqual(self.connect_with(payload=self.payload(ai="on", survey_refresh_commits=5))[0], 0)
        self.assertNotIn("autoInject", self.config())
        self.assertEqual(self.config()["surveyRefreshCommits"], 5)

    def test_unknown_bank_refused_before_anything_is_written(self):
        code, out, err = self.connect_with("--map-path", "~/x=test-nope")
        self.assertEqual(code, 1)
        self.assertIn("not banks of", err)
        self.assertIn("test-nope", err)
        self.assertFalse((self.home / ".hindsight" / "coding-agent.json").exists())
        self.assertFalse(self.log.exists())  # the installer never ran
        code, out, err = self.connect_with("--bank", "test-nope")
        self.assertEqual(code, 1)
        self.assertIn("test-nope", err)

    def test_adopting_a_machine_configured_before(self):
        existing = self.home / ".hindsight" / "coding-agent.json"
        existing.parent.mkdir()
        existing.write_text(json.dumps({"retainSessions": False, "mapPathToBank": {"~/old": "test-b"},
                                        "retainTags": ["team:a"], "reflectBudget": "mid"}))
        code, out, err = self.connect_with("--tag", "host:{hostname}")
        self.assertEqual(code, 0, err)
        config = self.config()
        self.assertIs(config["retainSessions"], False)
        self.assertEqual(config["reflectBudget"], "mid")
        self.assertEqual(config["mapPathToBank"], {"~/old": "test-b"})
        self.assertEqual(config["retainTags"], ["team:a", f"host:{HOST}"])
        backups = list((self.home / ".synedara" / "backups").iterdir())
        self.assertEqual(json.loads((backups[0] / ".hindsight" / "coding-agent.json").read_text())["retainTags"],
                         ["team:a"])

    def test_client_settings_refusals(self):
        bad = Path(self.tmp.name, "bad.json")
        for content, text in (({"bankk": "x"}, "unknown keys bankk"), ({"retainTags": "a"}, "retainTags must be"),
                              ({"mapPathToBank": {"~/a": ""}}, "non-empty")):
            bad.write_text(json.dumps(content))
            code, out, err = self.connect_with("--client-settings", str(bad))
            self.assertEqual(code, 1, content)
            self.assertIn(text, err)

    def test_local_options_are_checked_before_the_one_time_code_is_used(self):
        """A typo in --client-settings or --map-path must not use up the enrollment code (port 9: nothing listens,
        so reaching the enrollment step would fail with a connection error instead)."""
        bad = Path(self.tmp.name, "bad.json")
        bad.write_text(json.dumps({"bankk": "x"}))
        for options, text in ((["--client-settings", str(bad)], "unknown keys bankk"),
                              (["--map-path", "no-equals-sign"], "--map-path expects PATH=BANK")):
            code, out, err = self.run_client("connect", "--server", self.server, "--code", "AAAAA-BBBBB-CCCCC-DDDDD",
                                             "--enroll-port", "9", "--agents", "claude-code", *options)
            self.assertEqual(code, 1, options)
            self.assertIn(text, err)

    def state(self):
        return json.loads((self.home / ".synedara" / "client.json").read_text())

    def test_the_servers_auto_inject_is_applied_at_ai_on(self):
        existing = self.home / ".hindsight" / "coding-agent.json"
        existing.parent.mkdir()
        existing.write_text(json.dumps({"autoReflect": True}))  # a machine set up before Synedara
        self.assertEqual(self.connect_with(payload=self.payload(ai="on", auto_inject="none"))[0], 0)
        self.assertEqual(self.config()["autoInject"], "none")  # the plugin ignores autoReflect once it is set
        self.assertEqual(self.connect_with(payload=self.payload(ai="off", auto_inject="pages"))[0], 0)
        self.assertEqual(self.config()["autoInject"], "none")  # ai=off: nothing to synthesize

    def test_auto_inject_off_is_lifted_when_the_server_turns_ai_on(self):
        self.assertEqual(self.connect_with()[0], 0)
        self.assertEqual(self.config()["autoInject"], "none")
        self.assertEqual(self.connect_with(payload=self.payload(ai="on"))[0], 0)
        self.assertNotIn("autoInject", self.config())
        self.assertNotIn("auto_inject_off", self.state())

    def test_the_users_value_comes_back_after_ai_off(self):
        existing = self.home / ".hindsight" / "coding-agent.json"
        existing.parent.mkdir()
        existing.write_text(json.dumps({"autoInject": "pages"}))
        self.assertEqual(self.connect_with()[0], 0)                               # ai=off
        self.assertEqual(self.config()["autoInject"], "none")
        self.assertEqual(self.connect_with()[0], 0)                               # ai=off again
        self.assertEqual(self.connect_with(payload=self.payload(ai="on"))[0], 0)  # ai=on
        self.assertEqual(self.config()["autoInject"], "pages")

    def test_a_none_the_user_set_is_kept(self):
        existing = self.home / ".hindsight" / "coding-agent.json"
        existing.parent.mkdir()
        existing.write_text(json.dumps({"autoInject": "none"}))
        self.assertEqual(self.connect_with(payload=self.payload(ai="on"))[0], 0)
        self.assertEqual(self.config()["autoInject"], "none")
        # also after an ai=off period, when it was already the user's value
        self.assertEqual(self.connect_with()[0], 0)
        self.assertEqual(self.connect_with(payload=self.payload(ai="on"))[0], 0)
        self.assertEqual(self.config()["autoInject"], "none")

    def test_a_value_changed_during_ai_off_is_kept(self):
        self.assertEqual(self.connect_with()[0], 0)
        config = self.config()
        config["autoInject"] = "recall"                                           # the user's choice since
        (self.home / ".hindsight" / "coding-agent.json").write_text(json.dumps(config))
        self.assertEqual(self.connect_with(payload=self.payload(ai="on"))[0], 0)
        self.assertEqual(self.config()["autoInject"], "recall")

    def test_unreadable_local_files_do_not_use_up_the_code(self):
        state = self.home / ".synedara" / "client.json"
        state.parent.mkdir()
        state.write_text("{broken")
        code, out, err = self.run_client("connect", "--server", self.server, "--code", "AAAAA-BBBBB-CCCCC-DDDDD",
                                         "--enroll-port", "9", "--agents", "claude-code")
        self.assertEqual(code, 1)
        self.assertIn("cannot be read as JSON", err)
        self.assertNotIn("Traceback", err)

    def test_removing_the_last_opt_in_path_keeps_opt_in_and_says_so(self):
        """The plugin's opt-in fails closed; Synedara never turns it off without being asked."""
        self.assertEqual(self.connect_with("--opt-in-path", "~/c")[0], 0)
        code, out, err = self.run_client("set", "--remove-opt-in-path", "~/c")
        self.assertEqual(code, 0, err)
        self.assertNotIn("optInPaths", self.config())
        self.assertIs(self.config()["optInOnly"], True)
        self.assertIn("memory is off everywhere", out)
        # with a mapped path left, opt-in still covers that path: no note
        self.assertEqual(self.run_client("set", "--opt-in-path", "~/d", "--map-path", "~/w=test-b")[0], 0)
        code, out, err = self.run_client("set", "--remove-opt-in-path", "~/d")
        self.assertEqual(code, 0, err)
        self.assertIs(self.config()["optInOnly"], True)
        self.assertNotIn("memory is off everywhere", out)

    def test_set_changes_routing_on_a_connected_machine(self):
        self.assertEqual(self.connect_with("--tag", "old", "--map-path", "~/b=test-b")[0], 0)
        self.engine.requests.clear()
        code, out, err = self.run_client("set", "--bank", "test-c", "--map-path", "~/c=test-c", "--remove-tag", "old",
                                         "--tag", "new", "--opt-in-path", "~/c")
        self.assertEqual(code, 0, err)
        config = self.config()
        self.assertEqual(config["bankId"], "test-c")
        self.assertEqual(config["mapPathToBank"], {"~/b": "test-b", "~/c": "test-c"})
        self.assertEqual(config["retainTags"], ["new"])
        self.assertEqual((config["optInPaths"], config["optInOnly"]), (["~/c"], True))
        self.assertEqual(config["apiToken"], TOKEN)              # nothing else touched
        self.assertEqual(config["autoInject"], "none")
        state = json.loads((self.home / ".synedara" / "client.json").read_text())
        self.assertEqual(state["bank"], "test-c")
        backups = sorted((self.home / ".synedara" / "backups").iterdir())  # connect's own, then set's
        saved = json.loads((backups[-1] / ".hindsight" / "coding-agent.json").read_text())
        self.assertEqual(saved["retainTags"], ["old"])                    # the config before `set`
        authenticated = [r for r in self.engine.requests if r[1] == "/v1/default/banks"]
        self.assertGreaterEqual(len(authenticated), 2)           # bank check and the verification call
        self.assertNotIn(TOKEN, out + err)
        # removing the last opt-in path and turning opt-in off
        code, out, err = self.run_client("set", "--remove-opt-in-path", "~/c", "--no-opt-in-only")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(list((self.home / ".synedara" / "backups").iterdir())), 3)  # never one shared
        self.assertNotIn("optInPaths", self.config())
        self.assertIs(self.config()["optInOnly"], False)

    def test_set_refusals_leave_the_config_alone(self):
        self.assertEqual(self.connect_with()[0], 0)
        before = self.config()
        code, out, err = self.run_client("set", "--map-path", "~/x=test-nope")
        self.assertEqual(code, 1)
        self.assertIn("test-nope", err)
        self.assertEqual(self.config(), before)
        code, out, err = self.run_client("set")
        self.assertEqual(code, 1)
        self.assertIn("nothing to change", err)

    def test_set_needs_a_connected_machine(self):
        code, out, err = self.run_client("set", "--bank", "test-b")
        self.assertEqual(code, 1)
        self.assertIn("not connected", err)


class BankListTest(unittest.TestCase):
    def test_every_page_of_the_server_bank_list_is_read(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, urlparse
        from .test_client_rollout import load_client
        ids = [f"test-{n:03d}" for n in range(250)]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                query = parse_qs(urlparse(self.path).query)
                offset, limit = int(query["offset"][0]), int(query["limit"][0])
                data = json.dumps({"banks": [{"bank_id": b} for b in ids[offset:offset + limit]],
                                   "total": len(ids)}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = load_client()
        self.assertEqual(client.server_banks(f"http://127.0.0.1:{server.server_address[1]}", "t"), set(ids))

        class Html(Handler):  # a 200 that is not the API (a proxy's page, say)
            def do_GET(self):
                data = b"<html>not the API</html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        server.RequestHandlerClass = Html
        with self.assertRaisesRegex(client.ClientError, "not JSON"):
            client.server_banks(f"http://127.0.0.1:{server.server_address[1]}", "t")


class EnrollmentDefaultsTest(unittest.TestCase):
    def test_payload_carries_the_server_defaults(self):
        tmp = runtime_dir()
        self.addCleanup(tmp.cleanup)
        runtime = Path(tmp.name)
        write_settings(runtime, {"SYNEDARA_BANKS": "test-a", "SYNEDARA_LAN_URL": "http://server.synedara.test:8750"},
                       [{"id": "test-a"}])
        from synedara_cli import main as cli
        from .support import FakeRunner
        with mock.patch.object(enroll, "serve", return_value=("enrolled", "10.0.0.9")) as serve, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["--runtime-dir", str(runtime), "client", "enroll"], runner=FakeRunner()), 0)
        payload = serve.call_args.args[3]
        self.assertEqual(payload["survey_refresh_commits"], 0)
        self.assertEqual(payload["ai"], "off")
        self.assertEqual(payload["page_trigger_cron"], "0 3 * * *")
        self.assertEqual(payload["auto_inject"], "none")  # the session-start reflect outlasts the hook's limit


if __name__ == "__main__":
    unittest.main()
