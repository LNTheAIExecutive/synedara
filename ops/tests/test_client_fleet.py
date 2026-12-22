"""Client fleet (guide 6.6): verification after install, the server's registry of client machines from
enrollment and the access log, status and check, and npx under nvm."""
import contextlib
import io
import json
import os
import stat
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from synedara_cli import clients, enroll, operations
from synedara_cli.settings import REPO, Install
from synedara_cli.util import SynedaraError

from .support import PLUGIN_VERSION, TOKEN, FakeRunner, result, starts
from .test_cli_operations import Base
from .test_client_rollout import ClientHarness

# A line the pinned caddy:2.11.6 wrote for a plugin request (captured while verifying the redaction).
ACCESS_LINE = ('{"level":"info","ts":1792845314.9540954,"logger":"http.log.access.log0","msg":"handled request",'
               '"request":{"remote_ip":"10.0.0.21","remote_port":"51630","client_ip":"10.0.0.21","proto":"HTTP/1.1",'
               '"method":"GET","host":"server.synedara.test:8750","uri":"/v1/default/banks","headers":{"Accept":["*/*"],'
               '"Authorization":["REDACTED"],"User-Agent":["hindsight-coding-agents/0.8.1"]}},"bytes_read":0,'
               '"user_id":"","duration":0.0006,"size":2,"status":200}')


class VerificationTest(ClientHarness):
    def tearDown(self):
        for key in ("FAKE_NPX_NO_HOOKS", "FAKE_NPX_ALTER"):
            os.environ.pop(key, None)
        super().tearDown()

    def test_connect_verifies_hooks_config_and_access(self):
        code, out, err = self.connect()
        self.assertEqual(code, 0, err)
        self.assertIn("verified", out)
        authenticated = [r for r in self.engine.requests if r[1] == "/v1/default/banks"]
        self.assertGreaterEqual(len(authenticated), 2)  # before writing, and the verification call

    def test_missing_hooks_fail(self):
        os.environ["FAKE_NPX_NO_HOOKS"] = "1"
        code, out, err = self.connect()
        self.assertEqual(code, 1)
        self.assertIn("claude-code: ~/.claude/settings.json is missing", err)
        self.assertIn("codex: ~/.codex/hooks.json is missing", err)
        self.assertIn("codex: ~/.codex/config.toml is missing", err)
        (self.home / ".codex").mkdir()
        (self.home / ".codex" / "hooks.json").write_text('{"hooks": {"Stop": []}}')
        (self.home / ".codex" / "config.toml").write_text("[other]\n")
        code, out, err = self.connect()
        self.assertEqual(code, 1)
        self.assertIn("codex: no Stop hook (codex-stop-hook.js) in ~/.codex/hooks.json", err)
        self.assertIn("codex: [mcp_servers.hindsight] not in ~/.codex/config.toml", err)
        self.assertFalse((self.home / ".synedara" / "client.json").exists())  # not recorded as connected

    def test_changed_config_fails(self):
        os.environ["FAKE_NPX_ALTER"] = "bankId"
        code, out, err = self.connect()
        self.assertEqual(code, 1)
        self.assertIn("plugin config: bankId is not what was written", err)

    def test_every_agent_of_the_installer_is_verified(self):
        """Not only claude-code and codex: each agent's registration in the files the installer writes for it
        (guide 6.6), hooks for hook agents, the plugin entry for plugin agents."""
        code, out, err = self.connect(agents="cursor-cli,opencode")
        self.assertEqual(code, 0, err)
        self.assertIn("verified", out)
        os.environ["FAKE_NPX_NO_HOOKS"] = "1"
        (self.home / ".cursor" / "hooks.json").write_text('{"version": 1, "hooks": {}}')
        (self.home / ".config" / "opencode" / "opencode.json").write_text('{"plugin": []}')
        code, out, err = self.connect(agents="cursor-cli,opencode")
        self.assertEqual(code, 1)
        self.assertIn("cursor-cli: no beforeSubmitPrompt hook (cursor-hook.js) in ~/.cursor/hooks.json", err)
        self.assertIn("opencode: coding-agents not in ~/.config/opencode/opencode.json", err)

    def test_registrations_made_by_an_agent_command_are_noted(self):
        code, out, err = self.connect(agents="claude-code")
        self.assertEqual(code, 0, err)
        self.assertIn("NOTE: claude-code: its MCP server is added with `claude mcp add`", out)

    def test_all_verifies_what_the_installer_registered(self):
        code, out, err = self.connect(agents="all")
        self.assertEqual(code, 0, err)
        self.assertIn("`--agents all` detected: claude-code, codex", out)
        os.environ["FAKE_NPX_NO_HOOKS"] = "1"
        for rel in (".claude/settings.json", ".codex/hooks.json"):
            (self.home / rel).write_text("{}")
        code, out, err = self.connect(agents="all")
        self.assertEqual(code, 1)
        self.assertIn("claude-code: no SessionStart hook", err)
        self.assertIn("codex: no SessionStart hook", err)

    def test_unknown_agent_fails_before_the_code_is_used(self):
        code, out, err = self.run_client("connect", "--server", self.server, "--code", "AAAAA-BBBBB-CCCCC-DDDDD",
                                         "--enroll-port", "9", "--agents", "claude-code,not-an-agent")
        self.assertEqual(code, 1)
        self.assertIn("not an agent the plugin installer knows: not-an-agent", err)

    def test_all_needs_every_detected_agent(self):
        """An agent the installer detected but skipped (opencode with an unparseable config, installer.ts:406-409)
        exits 0; it must not pass because another agent was registered."""
        os.environ["FAKE_NPX_DETECTED"] = "claude-code,opencode"
        self.addCleanup(os.environ.pop, "FAKE_NPX_DETECTED", None)
        os.environ["FAKE_NPX_SKIP"] = "opencode"
        self.addCleanup(os.environ.pop, "FAKE_NPX_SKIP", None)
        code, out, err = self.connect(agents="all")
        self.assertEqual(code, 1)
        self.assertIn("opencode: ~/.config/opencode/opencode.jsonc is missing", err)

    def test_agent_files_are_backed_up(self):
        cursor = self.home / ".cursor"
        cursor.mkdir(parents=True)
        (cursor / "hooks.json").write_text('{"version": 1, "hooks": {"stop": [{"command": "mine"}]}}')
        code, out, err = self.connect(agents="cursor-cli")
        self.assertEqual(code, 0, err)
        backup = next((self.home / ".synedara" / "backups").iterdir())
        self.assertIn('"mine"', (backup / ".cursor" / "hooks.json").read_text())

    def test_all_and_agent_homes_outside_home_are_backed_up(self):
        kimi = Path(self.tmp.name, "kimi-elsewhere")
        kimi.mkdir()
        (kimi / "config.toml").write_text("# mine\n")
        (self.home / ".cursor").mkdir(parents=True)
        (self.home / ".cursor" / "hooks.json").write_text('{"mine": true}')
        with mock.patch.dict(os.environ, {"KIMI_CODE_HOME": str(kimi)}):
            self.assertEqual(self.connect(agents="all")[0], 0)
        backup = next((self.home / ".synedara" / "backups").iterdir())
        self.assertEqual((backup / ".cursor" / "hooks.json").read_text(), '{"mine": true}')
        self.assertEqual((backup / "outside-home" / Path(*kimi.parts[1:]) / "config.toml").read_text(), "# mine\n")

    def test_update_that_only_refreshes_instructions_verifies(self):
        self.assertEqual(self.connect()[0], 0)
        self.engine.instructions[self.client.instructions_key(TOKEN) + ".md"] = "New instructions.\n"
        (self.home / ".claude" / "settings.json").write_text("{}")
        code, out, err = self.run_client("update")
        self.assertEqual(code, 1)
        self.assertIn("claude-code: no SessionStart hook", err)
        self.assertIn("The previous configs were restored from", err)
        self.assertEqual(json.loads((self.home / ".claude" / "settings.json").read_text()), {})  # as before update

    def test_set_verifies_the_registration_too(self):
        self.assertEqual(self.connect()[0], 0)
        (self.home / ".claude" / "settings.json").write_text("{}")
        code, out, err = self.run_client("set", "--tag", "x")
        self.assertEqual(code, 1)
        self.assertIn("claude-code: no SessionStart hook", err)

    def test_update_verifies_too(self):
        self.assertEqual(self.connect()[0], 0)
        self.engine.plugin_version = "9.9.9"
        os.environ["FAKE_NPX_NO_HOOKS"] = "1"
        (self.home / ".claude" / "settings.json").write_text("{}")  # hooks gone, and the installer adds none
        code, out, err = self.run_client("update")
        self.assertEqual(code, 1)
        self.assertIn("claude-code: no UserPromptSubmit hook", err)
        state = json.loads((self.home / ".synedara" / "client.json").read_text())
        self.assertEqual(state["plugin_version"], PLUGIN_VERSION)  # not recorded as updated

    def detected(self, agents):
        os.environ["FAKE_NPX_DETECTED"] = agents
        self.addCleanup(os.environ.pop, "FAKE_NPX_DETECTED", None)

    def test_update_connects_agents_installed_since(self):
        self.detected("claude-code")
        self.assertEqual(self.connect(agents="all")[0], 0)
        self.detected("claude-code,codex")  # codex installed on the machine after connect
        code, out, err = self.run_client("update")
        self.assertEqual(code, 0, err)
        calls = json.loads(self.log.read_text())
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1]["argv"][1:4], [f"@vectorize-io/hindsight-coding-agents@{PLUGIN_VERSION}",
                                                  "install", "all"])  # the server's version, not npm's latest
        self.assertIn("codex", out)
        state = json.loads((self.home / ".synedara" / "client.json").read_text())
        self.assertEqual((state["agents"], state["wired"]), (["all"], ["claude-code", "codex"]))
        self.assertIs(json.loads((self.home / ".hindsight" / "coding-agent.json").read_text())["autoUpdate"], False)

    def test_update_with_named_agents_and_the_same_version_installs_nothing(self):
        self.assertEqual(self.connect(agents="claude-code")[0], 0)
        code, out, err = self.run_client("update")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(json.loads(self.log.read_text())), 1)

    def test_update_agents_changes_the_selection(self):
        self.assertEqual(self.connect(agents="claude-code")[0], 0)
        code, out, err = self.run_client("update", "--agents", "all")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(self.log.read_text())[-1]["argv"][2:4], ["install", "all"])
        state = json.loads((self.home / ".synedara" / "client.json").read_text())
        self.assertEqual((state["agents"], state["wired"]), (["all"], ["claude-code", "codex"]))
        code, out, err = self.run_client("update", "--agents", "codex,not-an-agent")
        self.assertEqual(code, 1)
        self.assertIn("not an agent the plugin installer knows: not-an-agent", err)
        self.assertEqual(len(json.loads(self.log.read_text())), 2)  # refused before anything ran

    def test_the_test_call_reports_host_and_wired_agents(self):
        sent = []
        real = self.client.http_get

        def spy(url, headers=None):
            sent.append((url, dict(headers or {})))
            return real(url, headers)
        self.client.http_get = spy
        self.detected("claude-code,codex")
        self.assertEqual(self.connect(agents="all")[0], 0)
        reports = [h for url, h in sent if "X-Synedara-Agents" in h and "Authorization" in h]
        self.assertTrue(reports, sent)
        self.assertEqual(reports[-1]["X-Synedara-Agents"], "claude-code,codex")
        self.assertEqual(reports[-1]["X-Synedara-Host"], self.client.short_hostname())

    def test_enrollment_sends_host_and_agents(self):
        sent = {}
        ready = threading.Event()
        box = {}
        payload = {"api_url": self.server, "token": "t", "plugin_version": PLUGIN_VERSION, "bank": "test-a",
                   "page_trigger_cron": "0 3 * * *"}
        thread = threading.Thread(target=lambda: box.setdefault("outcome", enroll.serve(
            "127.0.0.1", 0, "CODE1-CODE2-CODE3-CODE4", payload, 1,
            lambda port: (box.setdefault("port", port), ready.set()), client=sent)))
        thread.start()
        ready.wait(5)
        status, _ = self.client.http_get(f"http://127.0.0.1:{box['port']}/enroll",
                                         {"X-Synedara-Code": "CODE1-CODE2-CODE3-CODE4", "X-Synedara-Host": "devbox",
                                          "X-Synedara-Agents": "claude-code,codex"})
        thread.join(5)
        self.assertEqual(status, 200)
        self.assertEqual(box["outcome"], ("enrolled", "127.0.0.1"))
        self.assertEqual(sent, {"host": "devbox", "agents": "claude-code,codex"})


def installer_files(home, dist, kimi, dsh):
    """What plugin 0.8.8's installer writes for each agent, shaped as in its source (installer.ts and
    harness/hook-lifecycle.ts; docs/plans/SYN-15.md). Independent of the client's own table."""
    def nested(prefix, events=("SessionStart", "UserPromptSubmit", "Stop")):
        scripts = {"SessionStart": f"{prefix}-sessionstart-hook.js", "UserPromptSubmit": f"{prefix}-hook.js",
                   "Stop": f"{prefix}-stop-hook.js"}
        return {e: [{"matcher": "", "hooks": [{"type": "command", "command": f'node "{dist}/{scripts[e]}"'}]}]
                for e in events}

    def flat(pairs):
        return {e: [{"command": f'node "{dist}/{script}"', "timeout": 30}] for e, script in pairs}
    mcp = json.dumps({"mcpServers": {"hindsight": {"command": "node", "args": [f"{dist}/mcp-server.js"]}}})
    toml_mcp = f'[mcp_servers.hindsight]\ncommand = "node"\nargs = ["{dist}/mcp-server.js"]\n'
    kimi_block = "# HINDSIGHT_CODING_AGENTS_KIMI_START\n" + "".join(
        f'[[hooks]]\nevent = "{e}"\ncommand = "node \\"{dist}/{s}\\""\n' for e, s in (
            ("SessionStart", "kimi-sessionstart-hook.js"), ("UserPromptSubmit", "kimi-hook.js"),
            ("Stop", "kimi-stop-hook.js"))) + "# HINDSIGHT_CODING_AGENTS_KIMI_END\n"
    process = {e: [{"hooks": [{"type": "process", "command": "node", "args": [f"{dist}/zcode-{s}.js"],
                               "timeoutMs": 30000}]}]
               for e, s in (("SessionStart", "sessionstart-hook"), ("UserPromptSubmit", "hook"), ("Stop", "stop-hook"))}
    return {
        "claude-code": {".claude/settings.json": {"hooks": nested("claude")}},
        "codex": {".codex/hooks.json": {"hooks": nested("codex")}, ".codex/config.toml": toml_mcp},
        "antigravity-cli": {".gemini/config/hooks.json": {"coding-agents": flat(
            (("PreInvocation", "antigravity-hook.js"), ("Stop", "antigravity-stop-hook.js")))},
            ".gemini/config/mcp_config.json": mcp},
        "devin-cli": {".config/devin/config.json": {"hooks": nested("devin")}, ".config/devin/mcp_config.json": mcp},
        "cursor-cli": {".cursor/hooks.json": {"version": 1, "hooks": flat(
            (("sessionStart", "cursor-sessionstart-hook.js"), ("beforeSubmitPrompt", "cursor-hook.js"),
             ("stop", "cursor-stop-hook.js")))}, ".cursor/mcp.json": mcp},
        "copilot-cli": {".copilot/hooks/hindsight-coding-agents.json": {"version": 1, "hooks": flat(
            (("sessionStart", "copilot-sessionstart-hook.js"), ("userPromptTransformed", "copilot-hook.js"),
             ("agentStop", "copilot-stop-hook.js")))}, ".copilot/mcp-config.json": mcp},
        "grok-build": {".grok/hooks/hindsight.json": {"hooks": nested("grok")},
                       ".grok/config.toml": "# HINDSIGHT_CODING_AGENTS_GROK_START\n" + toml_mcp},
        "qwen-code": {".qwen/settings.json": {"hooks": nested("qwen")}},
        "kimi-code": {f"{kimi}/config.toml": kimi_block, f"{kimi}/mcp.json": mcp},
        "factory-droid": {".factory/hooks.json": nested("droid"), ".factory/mcp.json": mcp},
        "zcode": {".zcode/cli/config.json": {"hooks": {"enabled": True, "events": process},
                                             "mcp": {"servers": {"hindsight": {"args": [f"{dist}/mcp-server.js"]}}}}},
        "traecode": {".trae/hooks.json": {"version": 1, "hooks": nested("traecode")}},
        "workbuddy": {".workbuddy/settings.json": {"hooks": nested("workbuddy")}, ".workbuddy/mcp.json": mcp},
        "codebuddy": {".codebuddy/settings.json": {"hooks": nested("codebuddy")}, ".codebuddy/mcp.json": mcp},
        "opencode": {".config/opencode/opencode.json": {"plugin": [f"{home}/.hindsight/coding-agents"]}},
        "opencode2": {".config/opencode/opencode.jsonc": '{\n  // mine\n  "plugin": ["' + f"{home}/.hindsight/coding-agents" + '"]\n}\n'},
        "kilo": {".config/kilo/kilo.json": {"plugin": [f"file://{dist}/kilo.js"]}},
        "pi": {".pi/agent/settings.json": {"extensions": [f"{dist}/pi.js"]}},
        "prime-agent": {".prime/agent/settings.json": {"extensions": [f"{dist}/prime-agent.js"]}},
        "dsh": {f"{dsh}/cordis.patch.yml": f"# HINDSIGHT_CODING_AGENTS_DSH_START\n- insert:\n  - id: hindsight\n"
                                         f'    name: "file://{dist}/dsh.js"\n# HINDSIGHT_CODING_AGENTS_DSH_END\n'},
        "cline-cli": {".cline/data/settings/cline_mcp_settings.json": mcp},
        "dcode": {".hindsight/.agents/plugins/marketplace.json": {"name": "someone-else", "plugins": []},
                  ".hindsight/hindsight-coding-agents-marketplace.json": {
                      "name": "hindsight-coding-agents", "plugins": [{"name": "hindsight-coding-agents"}]}},
    }


class HarnessTableTest(unittest.TestCase):
    """Every agent of the installer: a registration shaped as the installer writes it passes; with a part
    missing it fails."""

    def setUp(self):
        from .test_client_rollout import load_client
        self.client = load_client()
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"KIMI_CODE_HOME": str(self.tmp / "kimi-home"),
                                                       "DSH_HOME": str(self.tmp / "dsh-home")}))

    def write(self, home, files):
        for rel, content in files.items():
            path = Path(rel) if rel.startswith("/") else home.path / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content if isinstance(content, str) else json.dumps(content))

    def test_each_agent(self):
        fixtures = installer_files(self.tmp / "h", f"{self.tmp}/h/.hindsight/coding-agents/dist",
                                   self.tmp / "kimi-home", self.tmp / "dsh-home")
        self.assertEqual(sorted(fixtures), sorted(self.client.HARNESSES))
        for agent, files in fixtures.items():
            with self.subTest(agent=agent):
                home = self.client.Home(self.tmp / f"home-{agent}")
                fixed = {str(k).replace(str(self.tmp / "h"), str(home.path)): (
                    json.loads(json.dumps(v).replace(str(self.tmp / "h"), str(home.path))) if not isinstance(v, str)
                    else v.replace(str(self.tmp / "h"), str(home.path))) for k, v in files.items()}
                fixed = {k.replace(str(self.tmp / "kimi-home"), str(self.tmp / "kimi-home" / agent))
                         .replace(str(self.tmp / "dsh-home"), str(self.tmp / "dsh-home" / agent)): v
                         for k, v in fixed.items()}
                with mock.patch.dict(os.environ, {"KIMI_CODE_HOME": str(self.tmp / "kimi-home" / agent),
                                                  "DSH_HOME": str(self.tmp / "dsh-home" / agent)}):
                    self.write(home, fixed)
                    self.assertEqual(self.client.registration_problems(home, agent), [])
                    # take one part away: the last event of the first hook file, or the needle text
                    rel, content = next(iter(fixed.items()))
                    if isinstance(content, dict):
                        events = content.get("hooks", content)
                        events = events.get("events", events) if isinstance(events, dict) else events
                        events = content.get("coding-agents", events)
                        if isinstance(events, dict) and events and all(isinstance(v, list) for v in events.values()):
                            events.pop(sorted(events)[-1])
                        else:
                            content = {}
                    else:
                        content = "# nothing of ours\n"
                    if agent == "dcode":
                        self.write(home, {".hindsight/hindsight-coding-agents-marketplace.json": {}})
                    else:
                        self.write(home, {rel: content})
                    self.assertTrue(self.client.registration_problems(home, agent), agent)


class NpxTest(unittest.TestCase):
    def setUp(self):
        from .test_client_rollout import load_client
        self.client = load_client()
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = self.client.Home(Path(self.tmp, "home"))

    def node(self, root, version):
        path = Path(root, "versions", "node", version, "bin", "npx")
        path.parent.mkdir(parents=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return str(path)

    def test_newest_under_nvm_when_not_on_path(self):
        nvm = Path(self.tmp, "nvm")
        self.node(nvm, "v18.19.0")
        newest = self.node(nvm, "v20.11.1")
        self.node(nvm, "v9.11.2")
        # HOME too: find_npx also looks under the running user's ~/.nvm, which differs per machine
        with mock.patch.dict(os.environ, {"NVM_DIR": str(nvm), "PATH": "/nonexistent", "HOME": self.tmp}):
            self.assertEqual(self.client.find_npx("npx", self.home), newest)
        home_nvm = self.node(self.home.path / ".nvm", "v22.1.0")
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent", "HOME": self.tmp}, clear=True):
            self.assertEqual(self.client.find_npx("npx", self.home), home_nvm)

    def test_exact_remedy(self):
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent", "HOME": self.tmp}, clear=True):
            with self.assertRaises(self.client.ClientError) as e:
                self.client.find_npx("npx", self.home)
        self.assertIn("Install Node.js 18 or newer", str(e.exception))
        self.assertIn("command -v npx", str(e.exception))
        self.assertIn("--npx PATH", str(e.exception))


class RegistryTest(Base):
    def test_enrollment_records_the_machine(self):
        with open(self.runtime / "settings.env", "a") as f:
            f.write("SYNEDARA_LAN_URL=http://server.synedara.test:8750\n")

        def fake_serve(bind, port, code, payload, minutes, ready, client=None):
            client.update({"host": "devbox", "agents": "claude-code,codex,bad agent!"})
            return "enrolled", "10.0.0.21"
        with mock.patch.object(enroll, "serve", side_effect=fake_serve), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.cli("client", "enroll", runner=FakeRunner())[0], 0)
        registry = json.loads((self.runtime / "clients.json").read_text())
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime / "clients.json").st_mode), 0o600)
        entry = registry["devbox"]
        self.assertEqual((entry["host"], entry["agents"], entry["plugin_version"], entry["peer"]),
                         ("devbox", ["claude-code", "codex"], PLUGIN_VERSION, "10.0.0.21"))
        self.assertTrue(entry["enrolled_at"])

    def test_access_log_sightings(self):
        seen = clients.sightings("synedara-gateway | " + ACCESS_LINE + "\nnot json\n"
                                 + ACCESS_LINE.replace("hindsight-coding-agents/0.8.1", "curl/8") + "\n")
        self.assertEqual(seen, {"10.0.0.21": (1792845314.9540954, "0.8.1")})

    def test_a_machine_is_confirmed_only_by_a_report_or_a_sighting_after_it_enrolled(self):
        install = Install(self.runtime)
        clients.record(install, "devbox", ["claude-code", "codex"], PLUGIN_VERSION, "10.0.0.21")
        enrolled = json.loads((self.runtime / "clients.json").read_text())["devbox"]["enrolled_at"]
        at = datetime.fromisoformat(enrolled).timestamp()
        report = (ACCESS_LINE.replace('"User-Agent":["hindsight-coding-agents/0.8.1"]',
                                      '"User-Agent":["Python-urllib/3.12"],"X-Synedara-Agents":["claude-code,codex"],'
                                      '"X-Synedara-Host":["devbox"]')
                  .replace('"uri":"/v1/default/banks"', '"uri":"/v1/default/banks?limit=1"'))
        for lines, confirmed in (([], False),
                                 ([report.replace("1792845314.9540954", str(at - 60))], False),  # before enrolling
                                 ([report.replace("1792845314.9540954", str(at + 5)).replace('"status":200',
                                                                                             '"status":401')], False),
                                 ([report.replace("1792845314.9540954", str(at + 5))], True)):  # the same agents
            runner = FakeRunner([(starts("docker", "logs"), result(stdout="\n".join(lines) + "\n"))])
            entry = clients.refresh(install, runner)["devbox"]
            self.assertIs(clients.confirmed(entry), confirmed, lines)
        self.assertTrue(json.loads((self.runtime / "clients.json").read_text())["devbox"]["confirmed_at"])
        clients.record(install, "devbox", ["codex"], PLUGIN_VERSION, "10.0.0.21")  # enrolled again
        self.assertFalse(clients.confirmed(clients.load(install)["devbox"]))
        sighting = ACCESS_LINE.replace("1792845314.9540954", str(datetime.now().timestamp() + 5))
        runner = FakeRunner([(starts("docker", "logs"), result(stdout=sighting + "\n"))])
        self.assertTrue(clients.confirmed(clients.refresh(install, runner)["devbox"]))  # the plugin's own call

    def test_agents_reported_after_install_replace_all(self):
        clients.record(Install(self.runtime), "devbox", ["all"], PLUGIN_VERSION, "10.0.0.21")
        enrolled = json.loads((self.runtime / "clients.json").read_text())["devbox"]["enrolled_at"]
        later = datetime.fromisoformat(enrolled).timestamp() + 5
        report = (ACCESS_LINE.replace('"User-Agent":["hindsight-coding-agents/0.8.1"]',
                                      '"User-Agent":["Python-urllib/3.12"],"X-Synedara-Agents":["claude-code,codex,bad agent!"],'
                                      '"X-Synedara-Host":["devbox"]')
                  .replace('"uri":"/v1/default/banks"', '"uri":"/v1/default/banks?limit=1"')
                  .replace("1792845314.9540954", str(later)))
        refused = report.replace('"status":200', '"status":401').replace("claude-code,codex", "codex")
        older = report.replace(str(later), str(later - 3600)).replace("claude-code,codex", "cursor-cli")
        runner = FakeRunner([(starts("docker", "logs"), result(stdout=older + "\n"))])
        self.assertEqual(clients.refresh(Install(self.runtime), runner)["devbox"]["agents"], ["all"])  # before enrolling
        runner = FakeRunner([(starts("docker", "logs"), result(stdout="\n".join([older, report, refused]) + "\n"))])
        registry = clients.refresh(Install(self.runtime), runner)
        self.assertEqual(registry["devbox"]["agents"], ["claude-code", "codex"])
        self.assertEqual(json.loads((self.runtime / "clients.json").read_text())["devbox"]["agents"],
                         ["claude-code", "codex"])

    def registered(self):
        clients.record(Install(self.runtime), "devbox", ["codex"], PLUGIN_VERSION, "10.0.0.21")
        clients.record(Install(self.runtime), "laptop", ["claude-code"], PLUGIN_VERSION, "10.0.0.99")
        return FakeRunner([(starts("docker", "logs"), result(stdout=ACCESS_LINE + "\n"))])

    def test_status_shows_the_registry_with_last_seen(self):
        runner = self.registered()
        runner.on(starts("docker", "compose"), result(stdout=json.dumps(
            {"Name": "synedara-engine", "State": "running", "Health": "healthy"}) + "\n"))
        code, out, err = self.cli("status", runner=runner)
        self.assertEqual(code, 0, err)
        self.assertIn("Client machines (2):", out)
        self.assertRegex(out, r"devbox\s+codex\s+plugin 0\.8\.1\s+last seen 2026-10-\d\dT")
        self.assertRegex(out, r"laptop\s+claude-code\s+plugin " + PLUGIN_VERSION.replace(".", r"\.") + r"\s+last seen never")
        self.assertRegex(out, r"laptop .*last seen never \(10\.0\.0\.99\) - enrolled, not confirmed")
        self.assertRegex(out, r"devbox .*\(10\.0\.0\.21\) - enrolled, not confirmed")  # seen only before enrolling
        stored = json.loads((self.runtime / "clients.json").read_text())["devbox"]
        self.assertEqual(stored["running_version"], "0.8.1")

    def test_check_reports_outdated_clients_as_information(self):
        findings = operations.Findings()
        operations.check_clients(Install(self.runtime), self.registered(), findings)
        self.assertFalse(findings.failed)
        self.assertEqual(findings.items, [("INFO", f"client devbox runs plugin 0.8.1, this server needs {PLUGIN_VERSION} "
                                                   "(update it with `synedara-client update` on that machine)")])


    def test_the_log_is_read_from_the_oldest_time_still_needed(self):
        install = Install(self.runtime)
        clients.record(install, "devbox", ["codex"], PLUGIN_VERSION, "10.0.0.21")
        registry = clients.load(install)
        registry["devbox"]["enrolled_at"] = "2026-10-20T08:00:00+00:00"
        registry["laptop"] = {"host": "laptop", "peer": "10.0.0.22", "enrolled_at": "2026-09-01T00:00:00+00:00",
                              "last_seen": "2026-10-25T00:00:00+00:00"}
        clients.save(install, registry)
        runner = FakeRunner([(starts("docker", "logs"), result())])
        clients.refresh(install, runner, write=False)
        self.assertEqual(runner.commands("docker", "logs")[0],
                         ["docker", "logs", "--since", "2026-10-20T08:00:00+00:00", "synedara-gateway"])

    def test_unreadable_access_log_is_visible(self):
        clients.record(Install(self.runtime), "devbox", ["codex"], PLUGIN_VERSION, "10.0.0.21")
        runner = FakeRunner([(starts("docker", "logs"),
                              result(1, stderr="Error: No such container: synedara-gateway"))])
        findings = operations.Findings()
        operations.check_clients(Install(self.runtime), runner, findings)
        self.assertIn(("WARNING", "client machines: last seen and running versions not read: cannot read the gateway "
                                  "access log (docker logs exit 1: Error: No such container: synedara-gateway)"),
                      findings.items)
        runner.on(starts("docker", "compose"), result(stdout=json.dumps(
            {"Name": "synedara-engine", "State": "running", "Health": "healthy"}) + "\n"))
        code, out, err = self.cli("status", runner=runner)
        self.assertIn("cannot read the gateway access log", err)
        self.assertIn("devbox", out)  # the registry is still shown

    def test_corrupt_registry_is_an_error_not_a_traceback(self):
        (self.runtime / "clients.json").write_text("{broken")
        with self.assertRaisesRegex(SynedaraError, "clients.json"):
            clients.load(Install(self.runtime))
        findings = operations.Findings()
        operations.check_clients(Install(self.runtime), FakeRunner(), findings)  # check goes on
        self.assertTrue(findings.failed)
        self.assertIn("client registry:", findings.items[0][1])
        with open(self.runtime / "settings.env", "a") as f:
            f.write("SYNEDARA_LAN_URL=http://server.synedara.test:8750\n")
        with mock.patch.object(enroll, "serve") as serve, contextlib.redirect_stdout(io.StringIO()):
            code, out, err = self.cli("client", "enroll", runner=FakeRunner())
        self.assertEqual(code, 1)
        serve.assert_not_called()  # no credentials handed over

    def test_unknown_running_version_is_named(self):
        install = Install(self.runtime)
        clients.save(install, {"devbox": {"host": "devbox", "peer": "10.0.0.21"}})
        findings = operations.Findings()
        operations.check_clients(install, FakeRunner([(starts("docker", "logs"), result())]), findings)
        self.assertEqual(len(findings.items), 1)
        self.assertIn("client devbox runs an unknown plugin version", findings.items[0][1])
        self.assertNotIn("None", findings.items[0][1])


class GatewayLogTest(unittest.TestCase):
    def test_instructions_are_not_logged(self):
        """The instructions URL is derived from the tenant key; the access log must not hand it to log readers
        (log_skip, Caddy 2.8 and later; checked on the pinned caddy:2.11.6)."""
        lan = (REPO / "gateway" / "lan.caddy").read_text()
        block = lan[lan.index("handle_path /synedara/i/*"):]
        self.assertIn("log_skip", block[:block.index("}")])

    def test_lan_listener_logs_access_without_credentials(self):
        lan = (REPO / "gateway" / "lan.caddy").read_text()
        self.assertIn("log {\n\t\toutput stdout\n\t\tformat json\n\t}", lan)
        for name in ("Caddyfile.local", "Caddyfile.online", "lan.caddy", "public.caddy", "auth-admin.caddy"):
            text = (REPO / "gateway" / name).read_text()
            self.assertNotIn("\tlog_credentials", text, name)


if __name__ == "__main__":
    unittest.main()
