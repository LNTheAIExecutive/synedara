"""Client rollout (guide §3.5): `synedara client enroll` and plugin/public/synedara-client."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from synedara_cli import enroll
from synedara_cli.settings import REPO

from .support import PLUGIN_VERSION, TOKEN, StubEngine

CLIENT = REPO / "plugin" / "public" / "synedara-client"


def load_client():
    loader = importlib.machinery.SourceFileLoader("synedara_client", str(CLIENT))
    spec = importlib.util.spec_from_loader("synedara_client", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


FAKE_NPX = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
log = Path(os.environ["FAKE_NPX_LOG"])
calls = json.loads(log.read_text()) if log.exists() else []
config = Path(os.environ["HINDSIGHT_CONFIG"])
calls.append({"argv": sys.argv[1:], "home": os.environ["HOME"], "config": json.loads(config.read_text())})
log.write_text(json.dumps(calls))
# like the official installer: rewrite the config (default permissions, bug B2)
data = json.loads(config.read_text())
data["serverMode"] = "self-hosted"
if os.environ.get("FAKE_NPX_ALTER"):  # a key the installer changes behind the client's back
    data[os.environ["FAKE_NPX_ALTER"]] = "altered"
config.write_text(json.dumps(data))
os.chmod(config, 0o644)
if os.environ.get("FAKE_NPX_SLEEP"):  # a registry that does not answer: progress shown, then nothing
    print("fetching the package", flush=True)
    import time
    time.sleep(float(os.environ["FAKE_NPX_SLEEP"]))
# and register the hooks of the named agents where 0.8.8 writes them (installer.ts)
home = Path(os.environ["HOME"])
agents = sys.argv[sys.argv.index("install") + 1:sys.argv.index("--server")]
if "all" in agents:  # what the real installer detects on this test machine, and says so (installer.ts:2468)
    agents = os.environ.get("FAKE_NPX_DETECTED", "claude-code,codex").split(",")
    print("\u2502  \u25cb detected: " + ", ".join(agents))
dist = f"{home}/.hindsight/coding-agents/dist"
if os.environ.get("FAKE_NPX_NO_HOOKS") != "1":
    if "cursor-cli" in agents:  # flat hooks and an MCP file (installer.ts:1205-1222)
        cursor = home / ".cursor"
        cursor.mkdir(parents=True, exist_ok=True)
        (cursor / "hooks.json").write_text(json.dumps({"version": 1, "hooks": {
            event: [{"command": f'node "{dist}/{script}"'}] for event, script in (
                ("sessionStart", "cursor-sessionstart-hook.js"), ("beforeSubmitPrompt", "cursor-hook.js"),
                ("stop", "cursor-stop-hook.js"))}}))
        (cursor / "mcp.json").write_text(json.dumps({"mcpServers": {"hindsight": {
            "command": "node", "args": [f"{dist}/mcp-server.js", "${workspaceFolder}"]}}}))
    if "opencode" in agents and os.environ.get("FAKE_NPX_SKIP") != "opencode":  # a plugin entry (installer.ts:402-418)
        opencode = home / ".config" / "opencode"
        opencode.mkdir(parents=True, exist_ok=True)
        (opencode / "opencode.json").write_text(json.dumps({"plugin": [f"{home}/.hindsight/coding-agents"]}))
    for agent, rel, prefix in (("claude-code", ".claude/settings.json", "claude"), ("codex", ".codex/hooks.json", "codex")):
        if agent in agents:
            path = home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            current = json.loads(path.read_text()) if path.exists() else {}
            current["hooks"] = {event: [{"matcher": "", "hooks": [{"type": "command",
                                "command": f'node "{home}/.hindsight/coding-agents/dist/{script}"'}]}]
                                for event, script in (("SessionStart", f"{prefix}-sessionstart-hook.js"),
                                                      ("UserPromptSubmit", f"{prefix}-hook.js"),
                                                      ("Stop", f"{prefix}-stop-hook.js"))}
            path.write_text(json.dumps(current))
    if "codex" in agents:
        toml = home / ".codex" / "config.toml"
        toml.write_text((toml.read_text() if toml.exists() else "") + '\\n[mcp_servers.hindsight]\\ncommand = "node"\\n')
"""


class EnrollServerTest(unittest.TestCase):
    def open_enrollment(self, minutes=0.05, code="AAAAA-BBBBB-CCCCC-DDDDD"):
        ready = threading.Event()
        box = {}

        def on_ready(port):
            box["port"] = port
            ready.set()

        def target():
            box["outcome"] = enroll.serve("127.0.0.1", 0, code, {"token": "t"}, minutes, on_ready)

        thread = threading.Thread(target=target)
        thread.start()
        ready.wait(5)
        return box, thread

    def get(self, port, code):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/enroll", headers={"X-Synedara-Code": code})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, None
        except OSError:
            return None, None

    def test_single_use(self):
        box, thread = self.open_enrollment(minutes=1)
        self.assertEqual(self.get(box["port"], "AAAAA-BBBBB-CCCCC-DDDDD"), (200, {"token": "t"}))
        thread.join(5)
        self.assertEqual(box["outcome"][0], "enrolled")
        self.assertEqual(self.get(box["port"], "AAAAA-BBBBB-CCCCC-DDDDD")[0], None)  # closed

    def test_wrong_codes_close_it(self):
        box, thread = self.open_enrollment(minutes=1)
        for _ in range(enroll.MAX_BAD_ATTEMPTS):
            self.assertEqual(self.get(box["port"], "WRONG")[0], 403)
        thread.join(5)
        self.assertEqual(box["outcome"][0], "too many wrong codes")

    def test_expires(self):
        box, thread = self.open_enrollment(minutes=0.01)
        thread.join(5)
        self.assertEqual(box["outcome"], ("expired", None))

    def test_an_idle_connection_blocks_neither_the_client_nor_the_expiry(self):
        import socket
        box, thread = self.open_enrollment(minutes=1)
        with socket.create_connection(("127.0.0.1", box["port"])):  # connects and sends nothing
            self.assertEqual(self.get(box["port"], "AAAAA-BBBBB-CCCCC-DDDDD"), (200, {"token": "t"}))
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(box["outcome"][0], "enrolled")
        box, thread = self.open_enrollment(minutes=0.02)
        with socket.create_connection(("127.0.0.1", box["port"])):
            thread.join(10)
            self.assertFalse(thread.is_alive(), "the listener did not stop at expiry")
        self.assertEqual(box["outcome"], ("expired", None))

    def test_an_idle_connection_is_closed_after_the_request_timeout(self):
        import socket
        from unittest import mock
        with mock.patch.object(enroll, "REQUEST_TIMEOUT", 0.5):
            box, thread = self.open_enrollment(minutes=0.1)
            with socket.create_connection(("127.0.0.1", box["port"])) as idle:
                idle.settimeout(5)
                self.assertEqual(idle.recv(1), b"")  # closed by the listener, not left open
            thread.join(10)

    def test_two_requests_with_the_code_get_it_once(self):
        box, thread = self.open_enrollment(minutes=1)
        results = []
        workers = [threading.Thread(target=lambda: results.append(self.get(box["port"], "AAAAA-BBBBB-CCCCC-DDDDD")[0]))
                   for _ in range(4)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(10)
        thread.join(5)
        self.assertEqual(results.count(200), 1, results)

    def test_code_shape(self):
        code = enroll.new_code()
        self.assertRegex(code, r"^[A-Z2-9]{5}(-[A-Z2-9]{5}){3}$")
        self.assertNotEqual(code, enroll.new_code())


class ClientHarness(unittest.TestCase):
    """A temporary HOME, a fake npx standing in for the official installer, and a stub engine."""

    def setUp(self):
        self.client = load_client()
        self.engine = StubEngine()
        self.engine.banks["test-a"] = {"mission": ""}
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name, "home")
        self.home.mkdir()
        self.npx = Path(self.tmp.name, "npx")
        self.npx.write_text(FAKE_NPX)
        self.npx.chmod(0o755)
        self.log = Path(self.tmp.name, "npx.json")
        os.environ["FAKE_NPX_LOG"] = str(self.log)
        self.server = f"http://127.0.0.1:{self.engine.port}"

    def tearDown(self):
        os.environ.pop("FAKE_NPX_LOG", None)
        self.engine.close()
        self.tmp.cleanup()

    def run_client(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.client.main(["--home", str(self.home), "--npx", str(self.npx), *argv])
        return code, out.getvalue(), err.getvalue()

    def enrollment(self, payload=None, code="AAAAA-BBBBB-CCCCC-DDDDD"):
        payload = payload or {"api_url": self.server, "token": TOKEN, "plugin_version": PLUGIN_VERSION, "bank": "test-a",
                              "page_trigger_cron": "0 3 * * *"}
        ready = threading.Event()
        box = {}

        def on_ready(port):
            box["port"] = port
            ready.set()

        thread = threading.Thread(target=lambda: box.setdefault(
            "outcome", enroll.serve("127.0.0.1", 0, code, payload, 1, on_ready)))
        thread.start()
        ready.wait(5)
        return box, thread

    def connect(self, code="AAAAA-BBBBB-CCCCC-DDDDD", agents="claude-code,codex", payload=None, extra=()):
        box, thread = self.enrollment(payload)
        outcome = self.run_client("connect", "--server", self.server, "--code", code,
                                  "--enroll-port", str(box["port"]), "--agents", agents, *extra)
        if outcome[0] != 0:
            # release the enrollment listener
            for _ in range(enroll.MAX_BAD_ATTEMPTS):
                try:
                    urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                        f"http://127.0.0.1:{box['port']}/enroll", timeout=2)
                except Exception:
                    pass
        thread.join(5)
        return outcome


class ClientTest(ClientHarness):
    def test_connect(self):
        code, out, err = self.connect()
        self.assertEqual(code, 0, err)
        config_path = self.home / ".hindsight" / "coding-agent.json"
        self.assertEqual(stat.S_IMODE(os.stat(config_path).st_mode), 0o600)  # restored after the installer
        calls = json.loads(self.log.read_text())
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertEqual(argv[:4], ["--yes", f"@vectorize-io/hindsight-coding-agents@{PLUGIN_VERSION}", "install", "claude-code"])
        self.assertEqual(argv[4:], ["codex", "--server", "self-hosted", "--api-url", self.server])
        self.assertNotIn(TOKEN, " ".join(argv))  # never in argv
        self.assertEqual(calls[0]["home"], str(self.home))
        written = calls[0]["config"]  # what the installer found: written before it ran
        self.assertEqual(written["apiToken"], TOKEN)
        self.assertEqual(written["apiUrl"], self.server)
        self.assertIs(written["autoUpdate"], False)
        self.assertEqual(written["pageTriggerCron"], "0 3 * * *")
        self.assertEqual(written["bankId"], "test-a")
        self.assertIs(written["dynamicBankId"], False)
        state = json.loads((self.home / ".synedara" / "client.json").read_text())
        self.assertEqual(state, {"server": self.server, "agents": ["claude-code", "codex"],
                                 "wired": ["claude-code", "codex"], "bank": "test-a", "plugin_version": PLUGIN_VERSION})
        self.assertNotIn(TOKEN, out + err)

    def test_connect_applies_the_routing_of_the_enrollment(self):
        routing = {"mapPathToBank": {"~/work/a": "test-a"}, "retainTags": ["team", "{hostname}"],
                   "optInPaths": ["~/work"], "optInOnly": True}
        payload = {"api_url": self.server, "token": TOKEN, "plugin_version": PLUGIN_VERSION, "bank": "test-a",
                   "page_trigger_cron": "0 3 * * *", "routing": routing}
        code, out, err = self.connect(payload=payload, extra=("--tag", "typed"))
        self.assertEqual(code, 0, err)
        written = json.loads(self.log.read_text())[0]["config"]
        self.assertEqual(written["mapPathToBank"], {"~/work/a": "test-a"})
        self.assertEqual(written["retainTags"], ["team", self.client.short_hostname(), "typed"])  # typed ones added
        self.assertEqual((written["optInPaths"], written["optInOnly"]), (["~/work"], True))

    def test_routing_to_a_bank_the_server_lacks_writes_nothing(self):
        payload = {"api_url": self.server, "token": TOKEN, "plugin_version": PLUGIN_VERSION, "bank": "test-a",
                   "page_trigger_cron": "0 3 * * *", "routing": {"mapPathToBank": {"~/x": "test-gone"}}}
        code, out, err = self.connect(payload=payload)
        self.assertEqual(code, 1)
        self.assertIn("test-gone", err)
        self.assertFalse((self.home / ".hindsight" / "coding-agent.json").exists())
        self.assertFalse(self.log.exists())  # the installer never ran

    def test_connect_keeps_existing_config_and_backs_it_up(self):
        existing = self.home / ".hindsight" / "coding-agent.json"
        existing.parent.mkdir()
        existing.write_text(json.dumps({"retainSessions": True}))
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "settings.json").write_text('{"theme": "dark"}')
        self.assertEqual(self.connect()[0], 0)
        self.assertTrue(json.loads(existing.read_text())["retainSessions"])
        backups = list((self.home / ".synedara" / "backups").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / ".claude" / "settings.json").read_text(), '{"theme": "dark"}')

    def test_an_installer_that_does_not_finish_is_stopped_and_the_configs_restored(self):
        config = self.home / ".hindsight" / "coding-agent.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"apiUrl": "http://old.test", "bankId": "mine"}))
        os.environ["FAKE_NPX_SLEEP"] = "30"
        self.addCleanup(os.environ.pop, "FAKE_NPX_SLEEP", None)
        started = time.monotonic()
        code, out, err = self.connect(extra=("--installer-timeout", "1"))
        self.assertLess(time.monotonic() - started, 20)
        self.assertNotEqual(code, 0)
        self.assertIn("fetching the package", out)  # the installer's output as it came
        self.assertIn("did not finish within 1 s", err)
        self.assertIn("restored", err)
        self.assertIn("new one-time code", err)
        self.assertEqual(json.loads(config.read_text()), {"apiUrl": "http://old.test", "bankId": "mine"})
        self.assertFalse((self.home / ".synedara" / "client.json").exists())

    def test_an_installer_that_fails_restores_the_configs(self):
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "settings.json").write_text('{"theme": "dark"}')
        self.npx.write_text("#!/bin/sh\necho 'npm ERR! 404' >&2\nmkdir -p \"$HOME/.codex\"\n"
                            "echo '{}' > \"$HOME/.codex/hooks.json\"\nexit 1\n")
        code, out, err = self.connect()
        self.assertNotEqual(code, 0)
        self.assertIn("npm ERR! 404", out + err)
        self.assertIn("restored", err)
        self.assertEqual((self.home / ".claude" / "settings.json").read_text(), '{"theme": "dark"}')
        self.assertFalse((self.home / ".hindsight" / "coding-agent.json").exists())  # it did not exist before
        self.assertFalse((self.home / ".codex" / "hooks.json").exists())

    def test_a_failed_verification_restores_the_configs(self):
        config = self.home / ".hindsight" / "coding-agent.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"apiUrl": "http://old.test", "bankId": "mine"}))
        os.environ["FAKE_NPX_NO_HOOKS"] = "1"  # the installer registers nothing: verification fails
        self.addCleanup(os.environ.pop, "FAKE_NPX_NO_HOOKS", None)
        code, out, err = self.connect()
        self.assertNotEqual(code, 0)
        self.assertIn("restored", err)
        self.assertIn("new one-time code", err)
        self.assertEqual(json.loads(config.read_text()), {"apiUrl": "http://old.test", "bankId": "mine"})
        self.assertFalse((self.home / ".synedara" / "client.json").exists())

    def test_the_enrollment_address_is_plain_http_and_keeps_ipv6_brackets(self):
        self.assertEqual(self.client.enroll_url("https://server.lan:8750", 8753), "http://server.lan:8753/enroll")
        self.assertEqual(self.client.enroll_url("http://[fd00::5]:8750", 8753), "http://[fd00::5]:8753/enroll")
        self.assertEqual(self.client.enroll_url("http://192.0.2.7:8750", 8753), "http://192.0.2.7:8753/enroll")

    def test_a_hindsight_config_elsewhere_is_refused_before_the_code_is_used(self):
        os.environ["HINDSIGHT_CONFIG"] = str(self.home / "elsewhere.json")
        self.addCleanup(os.environ.pop, "HINDSIGHT_CONFIG", None)
        box, thread = self.enrollment()
        code, out, err = self.run_client("connect", "--server", self.server, "--code", "AAAAA-BBBBB-CCCCC-DDDDD",
                                         "--enroll-port", str(box["port"]), "--agents", "claude-code")
        self.assertNotEqual(code, 0)
        self.assertIn("HINDSIGHT_CONFIG", err)
        self.assertIn("not used", err)
        self.assertEqual(self.get_code(box["port"]), 200)  # the code still works
        thread.join(5)
        os.environ["HINDSIGHT_CONFIG"] = str(self.home / ".hindsight" / "coding-agent.json")  # the same file: fine
        self.assertEqual(self.connect()[0], 0)

    def get_code(self, port):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/enroll",
                                     headers={"X-Synedara-Code": "AAAAA-BBBBB-CCCCC-DDDDD"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as resp:
            return resp.status

    def test_wrong_code(self):
        code, out, err = self.connect(code="WRONG-CODE")
        self.assertEqual(code, 1)
        self.assertIn("enrollment refused (HTTP 403)", err)
        self.assertFalse((self.home / ".hindsight").exists())

    def test_agents_required_and_never_implicit(self):
        code, out, err = self.run_client("connect", "--server", self.server, "--code", "x", "--enroll-port", "1",
                                         "--agents", "")
        self.assertEqual(code, 1)
        self.assertIn("--agents is required", err)

    def test_missing_npx(self):
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            code = self.client.main(["--home", str(self.home), "--npx", "/nonexistent/npx", "connect", "--server",
                                     self.server, "--code", "x", "--enroll-port", "1", "--agents", "codex"])
        self.assertEqual(code, 1)
        self.assertIn("not an executable file", out.getvalue())

    def test_update_follows_the_server(self):
        self.assertEqual(self.connect()[0], 0)
        code, out, err = self.run_client("update")
        self.assertEqual(code, 0, err)
        self.assertIn(f"Already on the required plugin version {PLUGIN_VERSION}", out)
        self.engine.plugin_version = "9.9.9"
        code, out, err = self.run_client("update")
        self.assertEqual(code, 0, err)
        calls = json.loads(self.log.read_text())
        self.assertEqual(calls[-1]["argv"][1:5], ["@vectorize-io/hindsight-coding-agents@9.9.9", "install",
                                                  "claude-code", "codex"])
        self.assertEqual(json.loads((self.home / ".synedara" / "client.json").read_text())["plugin_version"], "9.9.9")

    def test_repoint(self):
        self.assertEqual(self.connect()[0], 0)
        other = StubEngine()
        try:
            new = f"http://127.0.0.1:{other.port}"
            code, out, err = self.run_client("repoint", "--server", new)
            self.assertEqual(code, 0, err)
            config = json.loads((self.home / ".hindsight" / "coding-agent.json").read_text())
            self.assertEqual(config["apiUrl"], new)
            self.assertEqual(config["apiToken"], TOKEN)  # everything else kept
            self.assertEqual(config["bankId"], "test-a")
            self.assertEqual(len(json.loads(self.log.read_text())), 1)  # no reinstall
        finally:
            other.close()

    def test_repoint_refused_when_new_server_rejects_credentials(self):
        self.assertEqual(self.connect()[0], 0)
        code, out, err = self.run_client("repoint", "--server", "http://127.0.0.1:1")
        self.assertEqual(code, 1)
        self.assertIn("cannot reach", err)

    def test_status(self):
        self.assertEqual(self.run_client("status")[0], 1)
        self.connect()
        code, out, err = self.run_client("status")
        self.assertEqual(code, 0)
        self.assertNotIn(TOKEN, out)


class InstallerLaunchTest(unittest.TestCase):
    """SYN-57: when `node` is not on the user's PATH (Node only under nvm), the installer is started with Node's
    absolute path and the user's own PATH, so the plugin writes that absolute path into the agents' hooks (plugin
    0.8.8 core/util.ts hookNode); with `node` on PATH nothing changes and the hooks keep `node`."""

    def setUp(self):
        self.client = load_client()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bin_dir = root / "versions/node/v24.0.0/bin"
        cli = root / "versions/node/v24.0.0/lib/node_modules/npm/bin/npx-cli.js"
        cli.parent.mkdir(parents=True)
        cli.write_text("// npm's npx")
        bin_dir.mkdir(parents=True)
        (bin_dir / "npx").symlink_to(Path("../lib/node_modules/npm/bin/npx-cli.js"))
        (bin_dir / "node").write_text("#!/bin/sh\n")
        (bin_dir / "node").chmod(0o755)
        self.npx, self.node, self.cli = str(bin_dir / "npx"), str(bin_dir / "node"), str(cli.resolve())
        self.bare = root / "bare-path"  # a PATH with no node on it
        self.bare.mkdir()

    def test_node_only_under_nvm(self):
        cmd, path = self.client.installer_command(self.npx, "0.8.8", ["codex"], "http://server.test:8750",
                                                  {"PATH": str(self.bare)})
        self.assertEqual(path, str(self.bare))  # the user's own PATH: no node on it for the installer either
        self.assertEqual(cmd[:4], [self.node, self.cli, "--yes", f"--package={self.client.PACKAGE}@0.8.8"])
        self.assertEqual(cmd[4], "-c")
        self.assertEqual(cmd[5], f"{self.node} \"$(command -v hindsight-coding-agents)\" install codex --server "
                                 "self-hosted --api-url http://server.test:8750")

    def test_node_on_path_keeps_the_plain_launch(self):
        on_path = self.bare / "node"
        on_path.write_text("#!/bin/sh\n")
        on_path.chmod(0o755)
        cmd, path = self.client.installer_command(self.npx, "0.8.8", ["codex"], "http://server.test:8750",
                                                  {"PATH": str(self.bare)})
        self.assertEqual(cmd[0], self.npx)
        self.assertEqual(path.split(os.pathsep)[0], str(Path(self.npx).parent))

    def test_an_npx_that_is_not_npms_keeps_the_plain_launch(self):
        other = Path(self.npx).parent / "npx-script"
        other.write_text("#!/bin/sh\n")
        other.chmod(0o755)
        cmd, _ = self.client.installer_command(str(other), "0.8.8", ["codex"], "http://server.test:8750",
                                               {"PATH": str(self.bare)})
        self.assertEqual(cmd[0], str(other))

    def test_arguments_are_quoted_for_the_shell(self):
        cmd, _ = self.client.installer_command(self.npx, "0.8.8", ["codex"], "http://server.test:8750/$(id)",
                                               {"PATH": str(self.bare)})
        self.assertIn("'http://server.test:8750/$(id)'", cmd[5])


class PluginVersionTest(unittest.TestCase):
    def test_served_version_follows_the_pinned_engine(self):
        """plugin/public/plugin-version moves with the submodule (guide §3.5, §10.2)."""
        from synedara_cli.operations import plugin_version
        self.assertEqual((REPO / "plugin" / "public" / "plugin-version").read_text().strip(), plugin_version())


if __name__ == "__main__":
    unittest.main()


class EnrollCommandTest(unittest.TestCase):
    def setUp(self):
        from .support import runtime_dir, write_settings
        self.tmp = runtime_dir()
        self.runtime = Path(self.tmp.name)
        write_settings(self.runtime, {"SYNEDARA_BANKS": "test-a"}, [{"id": "test-a", "mission": ""}])

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *argv):
        from synedara_cli import main as cli
        from .support import FakeRunner
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["--runtime-dir", str(self.runtime), "client", *argv], runner=FakeRunner())
        return code, err.getvalue()

    def test_needs_lan_url(self):
        code, err = self.cli("enroll")
        self.assertEqual(code, 1)
        self.assertIn("SYNEDARA_LAN_URL is not set", err)

    def test_bank_must_be_configured(self):
        with open(self.runtime / "settings.env", "a") as f:
            f.write("SYNEDARA_LAN_URL=http://server.synedara.test:8750\n")
        code, err = self.cli("enroll", "--bank", "other")
        self.assertEqual(code, 1)
        self.assertIn("not one of the configured banks", err)

    def enroll_with(self, *argv):
        """`client enroll` with the listener replaced: what it would serve, and its outcome."""
        from unittest import mock
        with open(self.runtime / "settings.env", "a") as f:
            f.write("SYNEDARA_LAN_URL=http://server.synedara.test:8750\n")
        served = {}

        def serve(bind, port, code, payload, minutes, on_ready=None, client=None):
            served.update(code=code, payload=payload, minutes=minutes)
            if on_ready:
                on_ready(8753)  # as the real listener does once it listens
            client.update({"host": "laptop", "agents": "claude-code"})
            return "enrolled", "192.0.2.7"
        from synedara_cli import main as cli
        from .support import FakeRunner
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(enroll, "serve", side_effect=serve), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli.main(["--runtime-dir", str(self.runtime), "client", "enroll", *argv], runner=FakeRunner())
        served["output"] = out.getvalue() + err.getvalue()
        return code, err.getvalue(), served

    def test_code_and_routing_from_files(self):
        code_file = self.runtime / "code"
        code_file.write_text(enroll.new_code())
        routing = self.runtime / "routing.json"
        routing.write_text(json.dumps({"mapPathToBank": {"~/work/a": "test-a"}, "retainTags": ["{hostname}"],
                                       "optInPaths": ["~/work"], "optInOnly": True}))
        code, err, served = self.enroll_with("--code-file", str(code_file), "--routing-file", str(routing))
        self.assertEqual(code, 0, err)
        self.assertEqual(served["code"], code_file.read_text())
        self.assertNotIn(served["code"], served["output"])  # kept off the job's output: the Console page shows it
        self.assertEqual(served["payload"]["routing"], json.loads(routing.read_text()))
        for bad, text in (({"mapPathToBank": {"~/x": "other"}}, "not one of the configured banks"),
                          ({"retainTags": [""]}, "non-empty text"), ({"color": "red"}, "unknown key"),
                          ({"optInOnly": "yes"}, "optInOnly")):
            routing.write_text(json.dumps(bad))
            code, err, served = self.enroll_with("--code-file", str(code_file), "--routing-file", str(routing))
            self.assertEqual(code, 1, bad)
            self.assertIn(text, err)
        code_file.write_text("1234")
        code, err, served = self.enroll_with("--code-file", str(code_file))
        self.assertEqual(code, 1)
        self.assertIn("not an enrollment code", err)
        for minutes in ("0", "-5", "1441"):
            code, err, served = self.enroll_with("--minutes", minutes)
            self.assertEqual(code, 1, minutes)
            self.assertIn("--minutes", err)

    def test_version(self):
        out = io.StringIO()
        from synedara_cli import main as cli
        from .support import FakeRunner
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["--runtime-dir", str(self.runtime), "client", "version"], runner=FakeRunner()), 0)
        self.assertEqual(out.getvalue().strip(), PLUGIN_VERSION)
