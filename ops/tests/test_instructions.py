"""Agent instructions (guide 6.7): operator text plus a bank table, delivered through the plugin's
toolGuideExtra at connect, update and set; printed for web assistants; never in a user's own files."""
import contextlib
import io
import json
import os
import stat
import unittest
from pathlib import Path

from synedara_cli import instructions
from synedara_cli.settings import Install, validate_banks
from synedara_cli.util import SynedaraError

from .support import TOKEN, runtime_dir, write_settings
from .test_cli_lifecycle import InstallHarness, run_cli
from .test_client_rollout import ClientHarness

BANKS = [{"id": "test-a", "purpose": "Decisions of team A"},
         {"id": "test-b", "mission": "\nRunbooks and incidents.\nSecond line."},
         {"id": "test-c", "template": {"version": "1", "bank": {"reflect_mission": "Customer notes"}}},
         {"id": "test-d"}]


class ComposeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = runtime_dir()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = Path(self.tmp.name)
        write_settings(self.runtime, {"SYNEDARA_BANKS": "test-a,test-b,test-c,test-d", "SYNEDARA_ACCESS": "online",
                                      "SYNEDARA_MCP_DEFAULT_BANK": "test-b"}, BANKS)
        self.install = Install(self.runtime)

    def test_purpose_falls_back_to_the_first_mission_line(self):
        self.assertEqual([instructions.purpose(b) for b in BANKS],
                         ["Decisions of team A", "Runbooks and incidents.", "Customer notes", "(no purpose given)"])

    def test_text_for_coding_agents_and_web_assistants(self):
        self.install.instructions_file.write_text("Write decisions, not chatter.\n")
        text = instructions.compose(self.install, self.install.settings())
        self.assertTrue(text.startswith("Write decisions, not chatter.\n\n## Memory banks"))
        self.assertIn("| `test-a` | Decisions of team A |", text)
        self.assertIn("| `test-d` | (no purpose given) |", text)
        self.assertNotIn("default bank", text)
        web = instructions.compose(self.install, self.install.settings(), web=True)
        self.assertIn("the default bank is `test-b`", web)
        out = io.StringIO()
        from synedara_cli import main as cli
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["--runtime-dir", str(self.runtime), "instructions", "--web"]), 0)
        self.assertEqual(out.getvalue(), web)

    def test_web_text_without_a_default_bank_names_none(self):
        """Only the online gateway injects SYNEDARA_MCP_DEFAULT_BANK; otherwise the text must not name one."""
        for settings in ({"SYNEDARA_BANKS": "test-a,test-b,test-c,test-d"},
                         {"SYNEDARA_BANKS": "test-a,test-b,test-c,test-d", "SYNEDARA_MCP_DEFAULT_BANK": "test-b"}):
            write_settings(self.runtime, settings, BANKS)  # access=local
            web = instructions.compose(Install(self.runtime), Install(self.runtime).settings(), web=True)
            self.assertNotIn("the default bank is", web)
            self.assertIn("There is no default bank: name the bank with the tool's bank_id in every call.", web)

    def test_purpose_is_one_line(self):
        for text in ("first\nsecond", "first\r\nsecond", "first\rsecond"):
            with self.assertRaisesRegex(SynedaraError, "purpose must be one line"):
                validate_banks([{"id": "test-a", "purpose": text}])
        validate_banks([{"id": "test-a", "purpose": "one line\r\n"}])

    def test_rendered_where_only_a_key_holder_finds_it(self):
        secrets = self.install.secrets()
        instructions.render(self.install, self.install.settings(), secrets)
        stale = self.install.rendered / "client" / "0000.md"
        stale.write_text("old")
        instructions.render(self.install, self.install.settings(), secrets)
        files = list((self.install.rendered / "client").iterdir())
        self.assertEqual([f.name for f in files], [instructions.path_key(TOKEN) + ".md"])
        self.assertEqual(stat.S_IMODE(os.stat(files[0]).st_mode), 0o600)
        self.assertNotIn(TOKEN, files[0].name)
        from .test_client_rollout import load_client
        self.assertEqual(load_client().instructions_key(TOKEN), instructions.path_key(TOKEN))  # client and server agree


class OperatorFileTest(InstallHarness):
    def test_instructions_option(self):
        text = Path(self.tmp.name, "rules.md")
        text.write_text("Always cite the source.\n")
        code, out, err = self.install("--instructions", str(text))
        self.assertEqual(code, 0, err)
        saved = self.runtime / "instructions.md"
        self.assertEqual(saved.read_text(), "Always cite the source.\n")
        self.assertEqual(stat.S_IMODE(os.stat(saved).st_mode), 0o600)
        rendered = self.runtime / "rendered" / "client" / (instructions.path_key(TOKEN) + ".md")
        self.assertIn("Always cite the source.", rendered.read_text())
        self.assertIn("| `test-a` | Notes of team A |", rendered.read_text())
        # an empty file clears them; the bank table stays
        empty = Path(self.tmp.name, "empty.md")
        empty.write_text("")
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "configure", "--instructions", str(empty)],
                                 self.runner)
        self.assertEqual(code, 0, err)
        self.assertNotIn("Always cite", rendered.read_text())
        self.assertIn("## Memory banks", rendered.read_text())

    def test_set_saves_and_serves_without_anything_else(self):
        from synedara_cli import core
        self.assertEqual(self.install()[0], 0)
        rendered = self.runtime / "rendered" / "client" / (instructions.path_key(TOKEN) + ".md")
        rules = Path(self.tmp.name, "rules.md")
        rules.write_text("  Cite the source.\n\n")
        self.runner.calls.clear()
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "instructions", "--set", str(rules)], self.runner)
        self.assertEqual(code, 0, err)
        self.assertEqual((self.runtime / "instructions.md").read_text(), "Cite the source.\n")
        self.assertIn("Cite the source.", rendered.read_text())
        self.assertIn("update", out)  # where machines pick it up
        self.assertEqual(self.runner.calls, [])  # no compose, no restart: the gateway serves the file as it is
        log = [json.loads(line) for line in (self.runtime / "console" / "changes.jsonl").read_text().splitlines()]
        self.assertEqual(log[-1]["action"], "instructions")
        self.assertIn("instructions.md", log[-1]["changed"])
        self.assertIn("agent instructions saved", log[-1]["changed"])  # readable in the Console's change log
        before = rendered.read_text()
        big = Path(self.tmp.name, "big.md")
        big.write_text("x" * (instructions.MAX_BYTES + 1))
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "instructions", "--set", str(big)], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("at most", err)
        self.assertEqual(rendered.read_text(), before)
        with core.InstallLock(Install(self.runtime), "upgrade", source="console", wait=0):
            outcome = core.run({"command": ["instructions"], "options": {"set": str(rules)},
                                "runtime_dir": str(self.runtime)}, runner=self.runner, progress=lambda e: None)
        self.assertEqual(outcome["outcome"], "failed")
        self.assertIn("upgrade", outcome["error"])
        from unittest import mock
        other = Path(self.tmp.name, "other.md")
        other.write_text("Other rules.")
        with mock.patch.object(instructions, "render", side_effect=OSError("disk full")):
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "instructions", "--set", str(other)],
                                     self.runner)
        self.assertEqual(code, 1)
        self.assertEqual((self.runtime / "instructions.md").read_text(), "Cite the source.\n")  # not half saved
        self.assertEqual(rendered.read_text(), before)
        empty = Path(self.tmp.name, "empty.md")
        empty.write_text("")
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "instructions", "--set", str(empty)], self.runner)
        self.assertEqual(code, 0, err)
        self.assertNotIn("Cite the source.", rendered.read_text())
        self.assertIn("## Memory banks", rendered.read_text())

    def test_refused_before_anything_is_written(self):
        big = Path(self.tmp.name, "big.md")
        big.write_text("x" * (instructions.MAX_BYTES + 1))
        code, out, err = self.install("--instructions", str(big))
        self.assertEqual(code, 1)
        self.assertIn("at most", err)
        self.assertFalse((self.runtime / "settings.env").exists())
        binary = Path(self.tmp.name, "bin.md")
        binary.write_bytes(b"\xff\xfe\x00")
        code, out, err = self.install("--instructions", str(binary))
        self.assertEqual(code, 1)
        self.assertIn("not UTF-8", err)


class DeliveryTest(ClientHarness):
    TEXT = "## Memory banks\n\n| bank | what belongs in it |\n|---|---|\n| `test-a` | Decisions |\n"

    def setUp(self):
        super().setUp()
        self.engine.instructions[instructions.path_key(TOKEN) + ".md"] = self.TEXT

    def guide(self):
        return json.loads((self.home / ".hindsight" / "coding-agent.json").read_text()).get("toolGuideExtra")

    def test_connect_puts_them_into_tool_guide_extra_and_keeps_the_users_text(self):
        existing = self.home / ".hindsight" / "coding-agent.json"
        existing.parent.mkdir()
        existing.write_text(json.dumps({"toolGuideExtra": "My own rule."}))
        (self.home / "AGENTS.md").write_text("mine")
        code, out, err = self.connect()
        self.assertEqual(code, 0, err)
        guide = self.guide()
        self.assertTrue(guide.startswith("My own rule.\n\n<!-- synedara:instructions:begin -->\n## Memory banks"))
        self.assertTrue(guide.endswith("<!-- synedara:instructions:end -->"))
        # the installer found them in place, so the verification compares them too
        self.assertEqual(json.loads(self.log.read_text())[0]["config"]["toolGuideExtra"], guide)
        # never a user's own instruction files
        self.assertEqual((self.home / "AGENTS.md").read_text(), "mine")
        self.assertFalse((self.home / ".claude" / "CLAUDE.md").exists())
        self.assertFalse((self.home / ".codex" / "AGENTS.md").exists())

    def test_update_and_set_refresh_them(self):
        self.assertEqual(self.connect()[0], 0)
        self.engine.instructions[instructions.path_key(TOKEN) + ".md"] = self.TEXT + "| `test-b` | New |\n"
        code, out, err = self.run_client("update")  # same plugin version: only the instructions change
        self.assertEqual(code, 0, err)
        self.assertIn("Agent instructions updated", out)
        self.assertIn("`test-b` | New", self.guide())
        self.assertEqual(self.guide().count("synedara:instructions:begin"), 1)
        self.engine.banks["test-b"] = {"config": {}}
        self.engine.instructions[instructions.path_key(TOKEN) + ".md"] = "Rules v3\n"
        code, out, err = self.run_client("set", "--bank", "test-b")
        self.assertEqual(code, 0, err)
        self.assertIn("Rules v3", self.guide())
        self.assertNotIn("New", self.guide())

    def test_a_server_error_is_not_mistaken_for_no_instructions(self):
        self.engine.instructions_status = 500
        code, out, err = self.connect()
        self.assertEqual(code, 1)
        self.assertIn("cannot fetch the agent instructions", err)
        self.assertIn("HTTP 500", err)
        self.assertIn("run `synedara client enroll` on the server again", err)
        self.assertFalse((self.home / ".hindsight" / "coding-agent.json").exists())

    def test_update_and_set_stop_on_a_server_error(self):
        self.assertEqual(self.connect()[0], 0)
        config = self.home / ".hindsight" / "coding-agent.json"
        before = config.read_bytes()
        backups_dir = self.home / ".synedara" / "backups"
        count = lambda: len(list(backups_dir.iterdir())) if backups_dir.exists() else 0  # noqa: E731
        backups = count()
        self.engine.instructions_status = 500
        for command in (["update"], ["set", "--tag", "x"]):
            with self.subTest(command=command[0]):
                code, out, err = self.run_client(*command)
                self.assertEqual(code, 1)
                self.assertIn("HTTP 500", err)
                self.assertEqual(config.read_bytes(), before)
                self.assertEqual(count(), backups)

    def test_server_without_instructions(self):
        self.engine.instructions.clear()
        code, out, err = self.connect()
        self.assertEqual(code, 0, err)
        self.assertIn("NOTE: no agent instructions from the server (HTTP 404)", out)
        self.assertIsNone(self.guide())


if __name__ == "__main__":
    unittest.main()
