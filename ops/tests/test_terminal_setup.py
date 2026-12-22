"""The interactive CLI install (guide Phase 7.13): the setup wizard's steps in the terminal, with its checks, its
choice lists and its defaults; a refused answer asked again; then the same install the wizard applies."""
import contextlib
import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli import lifecycle, llm_engine, models, terminal_setup
from synedara_cli.util import SynedaraError, read_env
from synedara_console import wizard

from .support import TOKEN, result
from .test_cli_lifecycle import InstallHarness, run_cli

PROVIDERS = [{"name": "openai", "requires_key": True, "default_model": "gpt-4o-mini"},
             {"name": "ollama", "requires_key": False, "default_model": "llama3"},
             {"name": "openai-codex", "requires_key": False, "default_model": "gpt-5"}]
OK_ROWS = [{"status": "ok", "slot": "default", "role": "llm", "provider": "openai", "model": "gpt-4o-mini"}]
ADMIN_KEY = "a-terminal-admin-key"
OAUTH_PASSWORD = "a-terminal-sign-in-pw"
LOGIN_ANSWERS = [("Admin UI key", ADMIN_KEY), ("Sign-in password", OAUTH_PASSWORD),
                 ("Tenant API key of an install", ""), ("MCP token of an install", "")]

LOCAL = ["http://memory.synedara.test:8750",  # address
         "1",  # AI: off
         "",  # no banks file
         "team-a: Decisions | Team A", "",  # banks, then finish
         "",  # no rules file
         "1",  # access: local
         "2",  # schedule: off
         "y"]  # install


class TerminalSetupTest(InstallHarness):
    def setUp(self):
        super().setUp()
        self.inputs = self.runtime / "console" / "terminal-input"

    def run_setup(self, answers, secrets=(), pipeline=None, providers=PROVIDERS, tests=(OK_ROWS,), extra=(),
                  fetch=None, logins=None):
        """The terminal setup with these answers; `pipeline` replaces the install it runs (None: recorded)."""
        answers, secrets, prompts, captured = list(answers), list(secrets), [], {}

        def ask(prompt=""):
            prompts.append(prompt)
            if not answers:
                raise AssertionError("asked more than answered:\n" + "\n".join(prompts[-5:]))
            answer = answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer() if callable(answer) else answer

        def ask_secret(prompt=""):
            prompts.append(prompt)
            for start, answer in (logins or LOGIN_ANSWERS):  # the access step's logins (SYN-48)
                if prompt.startswith(start):
                    return answer() if callable(answer) else answer
            return secrets.pop(0)

        def install(install_, runner, args, again=None):
            captured.update(args=args, again=again, settings=read_env(args.settings),
                            banks=json.loads(Path(args.banks_file).read_text()),
                            rules=Path(args.instructions).read_text(),
                            llm=read_env(args.llm_env) if args.llm_env else None,
                            secrets=read_env(args.secrets_file) if args.secrets_file else None,
                            codex=[Path(d.partition("=")[2] if "=" in d.split("/")[0] else d, "auth.json").read_text()
                                   for d in args.codex_login or []],
                            modes={p.name: stat.S_IMODE(os.stat(p).st_mode) for p in self.inputs.rglob("*")},
                            folder_mode=stat.S_IMODE(os.stat(self.inputs).st_mode))
            return 0
        test_results = list(tests)

        def test(install_, runner, provider, env):
            captured.setdefault("test_modes", []).append((stat.S_IMODE(os.stat(env.parent).st_mode),
                                                          stat.S_IMODE(os.stat(env).st_mode)))
            outcome = test_results.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        with mock.patch("builtins.input", side_effect=ask), mock.patch("getpass.getpass", side_effect=ask_secret), \
                mock.patch.object(terminal_setup, "interactive", return_value=True), \
                mock.patch.object(lifecycle, "cmd_install_from_args", side_effect=pipeline or install,
                                  autospec=pipeline is not None) as runs, \
                (mock.patch.object(llm_engine, "providers", return_value=providers) if providers is not None
                 else contextlib.nullcontext()), \
                mock.patch.object(llm_engine, "test", side_effect=test), \
                mock.patch.object(models, "fetch", side_effect=fetch or SynedaraError("no model list in this test")):
            if pipeline is not None:
                runs.side_effect = pipeline
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "install", "--interactive", *extra],
                                     self.runner)
        self.assertEqual(answers, [], "not every answer was asked for")
        return code, out, err, prompts, captured

    def test_the_wizards_steps_in_its_order_in_plain_words(self):
        code, out, err, prompts, captured = self.run_setup(LOCAL)
        self.assertEqual(code, 0, err)
        headings = [line.strip("= ").strip() for line in out.splitlines() if line.startswith("== ")]
        self.assertEqual(headings, [label for _, label in wizard.STEPS])
        self.assertFalse([p for p in prompts if "SYNEDARA_" in p], "a raw setting name in a question")
        self.assertIn("1) off: store and recall", out)  # the wizard's own choice list, numbered
        self.assertIn("Address for clients: http://memory.synedara.test:8750", out)  # the wizard's summary
        self.assertEqual(captured["settings"]["SYNEDARA_LAN_URL"], "http://memory.synedara.test:8750")
        self.assertEqual(captured["banks"], [{"id": "team-a", "mission": "Decisions", "purpose": "Team A"}])
        self.assertFalse(captured["args"].schedule)
        self.assertFalse(captured["args"].reinstall)
        self.assertEqual(captured["again"], terminal_setup.AGAIN)
        self.assertEqual(captured["folder_mode"], 0o700)
        self.assertEqual(set(captured["modes"].values()), {0o600})
        self.assertFalse(self.inputs.exists())  # removed afterwards

    def test_a_refused_answer_is_asked_again_with_the_cores_error(self):
        answers = ["", "",  # empty twice: asked again each time, never given up
                   "not an address", "not an address", "http://memory.synedara.test:8750",
                   "1",  # AI off
                   "", "",  # no banks file; an empty bank list: refused, asked again
                   "", "",  # and again
                   "bad id!: x", "",  # refused (invalid id), asked again
                   "team-a", "",
                   "",  # no rules
                   "2",  # online
                   "mcp.synedara.test", "mcp.synedara.test", "https://mcp.synedara.test",
                   "https://mcp.synedara.test", "http://memory.synedara.test:8752", "team-a", "",
                   "2", "127.0.0.1", "",  # the proxy on another host; a loopback bind; no proxy address
                   "auth.synedara.test",  # the sign-in host asked again (it must differ)
                   "https://auth.synedara.test",  # its URL asked again (it must use that host)
                   "0.0.0.0",  # the bind asked again (a proxy on another host cannot reach loopback)
                   "1", "x", "x",  # schedule on; refused guard and check times
                   "", "",  # each asked again with its default (not the refused value): Enter takes it
                   "y"]
        code, out, err, prompts, captured = self.run_setup(answers)
        self.assertEqual(code, 0, err)
        address_error = wizard.check_address({"lan_url": "not an address"}, None)[2]["lan_url"]
        self.assertIn(address_error, out)  # word for word the wizard's (the core's) error
        self.assertIn("Enter the address client machines use", out)
        self.assertIn("banks must not be empty", out)
        self.assertIn("invalid bank id", out)
        self.assertIn("must differ", out)
        self.assertEqual(captured["settings"]["SYNEDARA_AUTH_HOSTNAME"], "auth.synedara.test")
        self.assertIn("cannot reach a loopback address", out)
        self.assertEqual(captured["settings"]["SYNEDARA_PUBLIC_BIND"], "0.0.0.0")
        self.assertIn("forward both https://mcp.synedara.test and https://auth.synedara.test to "
                      "http://memory.synedara.test:", out)
        default_bank = next(label for name, _, label in wizard.ONLINE_FIELDS if name == "default_bank")
        self.assertIn(default_bank + ": ", prompts)  # a field, as in the wizard: no default offered
        self.assertNotIn("SYNEDARA_SCHEDULE_GUARD", captured["settings"])  # its default: nothing recorded
        self.assertTrue(captured["args"].schedule)

    def test_ai_on_with_the_engines_providers(self):
        answers = ["http://memory.synedara.test:8750", "2",  # AI on
                   "1", "", "",  # openai, from the engine's list; its own address; model: the engine's default
                   "",  # no further LLM settings
                   "1", "", "",  # the empty key refused: the provider asked again (another may need none)
                   "y",  # test the connection
                   "", "team-a", "", "", "1", "2", "y"]
        code, out, err, prompts, captured = self.run_setup(answers, secrets=["", "sk-test-key"])
        self.assertEqual(code, 0, err)
        self.assertIn("1) openai (API key): OpenAI API", out)  # the wizard's groups, in its order
        self.assertIn("3) ollama (Model on your own machine): Ollama", out)
        self.assertIn("openai needs a credential", out)
        self.assertEqual(captured["llm"], {"HINDSIGHT_API_LLM_MODEL": "gpt-4o-mini",
                                           "HINDSIGHT_API_LLM_API_KEY": "sk-test-key"})
        self.assertEqual(captured["settings"]["SYNEDARA_LLM_PROVIDER"], "openai")
        self.assertNotIn("sk-test-key", out + err)
        self.assertEqual(captured["test_modes"], [(0o700, 0o600)])  # the connection test's key file: private
        self.assertNotIn("test-llm.env", captured["modes"])  # and gone after the test

    def test_further_llm_settings_come_from_a_file(self):
        extra = Path(self.tmp.name, "llm-extra.env")
        extra.write_text("HINDSIGHT_API_LLM_1_PROVIDER=openai\nHINDSIGHT_API_LLM_1_MODEL=gpt-4o\n"
                         "HINDSIGHT_API_LLM_1_API_KEY=sk-member\nHINDSIGHT_API_LLM_TIMEOUT=30\n")
        answers = ["http://memory.synedara.test:8750", "2", "1", "", "", str(extra), "n",
                   "", "team-a", "", "", "1", "2", "y"]
        code, out, err, prompts, captured = self.run_setup(answers, secrets=["sk-test-key"])
        self.assertEqual(code, 0, err)
        self.assertEqual(captured["llm"]["HINDSIGHT_API_LLM_1_API_KEY"], "sk-member")
        self.assertEqual(captured["llm"]["HINDSIGHT_API_LLM_TIMEOUT"], "30")
        self.assertEqual(captured["llm"]["HINDSIGHT_API_LLM_STRATEGY"], '{"mode":"failover"}')
        self.assertNotIn("sk-member", out + err + "".join(prompts))

    def test_a_member_line_the_wizard_refuses_asks_for_the_file_again(self):
        extra = Path(self.tmp.name, "llm-extra.env")
        extra.write_text("HINDSIGHT_API_LLM_1_PROVIDER=ollama\nHINDSIGHT_API_LLM_1_MODEL=llama3\n")
        fixed = Path(self.tmp.name, "llm-fixed.env")
        fixed.write_text("HINDSIGHT_API_LLM_1_PROVIDER=ollama\nHINDSIGHT_API_LLM_1_MODEL=llama3\n"
                         "HINDSIGHT_API_LLM_1_BASE_URL=http://192.0.2.5:11434/v1\n")
        answers = ["http://memory.synedara.test:8750", "2", "1", "", "", str(extra), str(fixed), "n",
                   "", "team-a", "", "", "1", "2", "y"]
        code, out, err, prompts, captured = self.run_setup(answers, secrets=["sk-test-key"])
        self.assertEqual(code, 0, err)
        self.assertIn("ollama needs its base URL", out)
        self.assertEqual(captured["llm"]["HINDSIGHT_API_LLM_1_BASE_URL"], "http://192.0.2.5:11434/v1")

    def test_the_model_is_chosen_from_the_providers_list(self):
        listed = [{"id": "gpt-4o", "name": ""}, {"id": "gpt-4o-mini", "name": "GPT-4o mini"}]
        answers = ["http://memory.synedara.test:8750", "2", "1", "", "",  # its own address; the listed default
                   "", "n", "", "team-a", "", "", "1", "2", "y"]
        code, out, err, prompts, captured = self.run_setup(answers, secrets=["sk-test-key"],
                                                           fetch=lambda provider, key, base: listed)
        self.assertEqual(code, 0, err)
        self.assertIn("2) gpt-4o-mini — GPT-4o mini", out)
        self.assertIn("Model: choose 1-2 [2]: ", prompts)
        self.assertEqual(captured["llm"]["HINDSIGHT_API_LLM_MODEL"], "gpt-4o-mini")

    def test_a_members_codex_login_is_asked_from_a_file(self):
        extra = Path(self.tmp.name, "llm-extra.env")
        extra.write_text("HINDSIGHT_API_LLM_1_PROVIDER=openai-codex\nHINDSIGHT_API_LLM_1_MODEL=gpt-5\n")
        login = Path(self.tmp.name, "member-auth.json")
        login.write_text('{"tokens": {"access_token": "member"}}')
        answers = ["http://memory.synedara.test:8750", "2", "1", "", "", str(extra), str(login),
                   "", "team-a", "", "", "1", "2", "y"]
        code, out, err, prompts, captured = self.run_setup(answers, secrets=["sk-test-key"])
        self.assertEqual(code, 0, err)
        self.assertIn("Codex login of Default: failover member 1: the path of the auth.json", "".join(prompts))
        self.assertEqual(captured["codex"], [login.read_text()])
        self.assertTrue(captured["args"].codex_login[0].startswith("1="))
        self.assertNotIn("Test the connection now?", "".join(prompts))  # a login: verified in the install

    def test_the_logins_are_asked_like_the_wizard_asks_them(self):
        """SYN-48 AC-5: the admin UI key twice (a short one refused and asked again), the client keys of a moved
        install, written to the install's secrets file and never echoed."""
        given = iter(["short", "short", ADMIN_KEY, ADMIN_KEY])
        logins = [("Admin UI key", lambda: next(given)), ("Tenant API key of an install", "the-old-tenant-key-1"),
                  ("MCP token of an install", "")]
        code, out, err, prompts, captured = self.run_setup(LOCAL, logins=logins)
        self.assertEqual(code, 0, err)
        self.assertIn("at least 12 characters", out)
        self.assertEqual(captured["secrets"], {"SYNEDARA_ADMIN_UI_KEY": ADMIN_KEY,
                                               "SYNEDARA_TENANT_API_KEY": "the-old-tenant-key-1"})
        self.assertNotIn(ADMIN_KEY, out + err)
        self.assertIn("Admin UI key: set", out)

    def test_a_local_model_server_is_asked_for_its_address(self):
        answers = ["http://memory.synedara.test:8750", "2", "3", "http://localhost:11434", "", "",
                   "http://192.0.2.5:11434", "", "n",  # localhost refused: the address and the model asked again
                   "", "team-a", "", "", "1", "2", "y"]
        code, out, err, prompts, captured = self.run_setup(answers)
        self.assertEqual(code, 0, err)
        self.assertIn("localhost is the engine's own container", out)
        self.assertEqual(captured["llm"], {"HINDSIGHT_API_LLM_MODEL": "llama3",
                                           "HINDSIGHT_API_LLM_BASE_URL": "http://192.0.2.5:11434"})

    def test_a_failed_connection_test_asks_the_ai_step_again_with_its_answers(self):
        answers = ["http://memory.synedara.test:8750", "2", "1", "", "", "", "y",
                   "", "", "", "", "", "y",  # AI, provider, address and model kept; the key kept; no extra; again
                   "", "team-a", "", "", "1", "2", "y"]
        code, out, err, prompts, captured = self.run_setup(
            answers, secrets=["sk-first", ""], tests=[SynedaraError("docker: no such image"), OK_ROWS])
        self.assertEqual(code, 0, err)
        self.assertIn("The connection test did not run: docker: no such image", out)
        self.assertIn("AI: choose 1-2 [2]: ", prompts)  # the answer given before is the default
        self.assertIn("Enter keeps the one given before", "".join(prompts))
        self.assertEqual(captured["llm"], {"HINDSIGHT_API_LLM_MODEL": "gpt-4o-mini",
                                           "HINDSIGHT_API_LLM_API_KEY": "sk-first"})

    def test_a_codex_login_from_a_file(self):
        login = Path(self.tmp.name, "auth.json")
        login.write_text('{"tokens": {"access_token": "t"}}')
        answers = ["http://memory.synedara.test:8750", "2", "2", "", "not-there.json", str(login), "", "",
                   "", "team-a", "", "", "1", "2", "y"]
        code, out, err, prompts, captured = self.run_setup(answers)
        self.assertEqual(code, 0, err)
        self.assertIn("not-there.json: cannot be read", out)
        self.assertEqual(captured["codex"], [login.read_text()])
        self.assertNotIn("Test the connection now?", "".join(prompts))  # verified during the install instead

    def test_a_provider_list_that_does_not_load_asks_the_ai_step_again(self):
        for providers, shown in (([], "The engine image lists no LLM provider (see `synedara llm providers`)"),
                                 (SynedaraError("docker pull: no route"),
                                  "The engine's provider list could not be loaded: docker pull: no route")):
            with self.subTest(shown=shown):
                answers = ["http://memory.synedara.test:8750", "2",  # on: the list does not load
                           "1"] + LOCAL[2:]  # asked again: off, then the other steps
                with mock.patch.object(llm_engine, "providers", side_effect=[providers]):
                    code, out, err, prompts, captured = self.run_setup(answers, providers=None)
                self.assertEqual(code, 0, err)
                self.assertIn(shown + ". Choose AI off, or on to load the list again.", out)
                self.assertNotIn("SYNEDARA_AI", captured["settings"])  # off, its default: nothing recorded

    def test_an_optional_value_given_before_can_be_emptied(self):
        extra = Path(self.tmp.name, "llm-extra.env")
        extra.write_text("HINDSIGHT_API_LLM_1_PROVIDER=openai\nHINDSIGHT_API_LLM_1_MODEL=gpt-4o\n"
                         "HINDSIGHT_API_LLM_1_API_KEY=sk-member\n")
        answers = ["http://memory.synedara.test:8750", "2", "1", "", "bad-model", str(extra), "y",
                   "", "", "", "gpt-4o-mini", "-", "y",  # asked again after the failed test: further settings emptied
                   "", "team-a", "", "", "1", "2", "y"]
        code, out, err, prompts, captured = self.run_setup(answers, secrets=["sk-test-key", ""],
                                                           tests=[OK_ROWS[:0] + [{**OK_ROWS[0], "status": "fail"}],
                                                                  OK_ROWS])
        self.assertEqual(code, 0, err)
        self.assertIn("Model [bad-model]: ", prompts)
        self.assertEqual(captured["llm"], {"HINDSIGHT_API_LLM_MODEL": "gpt-4o-mini",
                                           "HINDSIGHT_API_LLM_API_KEY": "sk-test-key"})

    def test_declined_or_ended_saves_nothing(self):
        left = self.inputs / "llm.env"
        left.parent.mkdir(parents=True)
        left.write_text("HINDSIGHT_API_LLM_API_KEY=left-by-a-killed-run\n")
        def first_answer():
            self.assertFalse(left.exists(), "a killed run's inputs were kept")
            return LOCAL[0]
        code, out, err, prompts, captured = self.run_setup([first_answer] + LOCAL[1:-1] + ["n"])
        self.assertEqual(code, 2)
        self.assertEqual(captured, {})
        self.assertFalse((self.runtime / "settings.env").exists())
        self.assertFalse(self.inputs.exists())
        code, out, err, prompts, captured = self.run_setup(LOCAL[:3] + [EOFError()])
        self.assertEqual(code, 2)
        self.assertIn("the input ended", err)
        self.assertNotIn("Traceback", err)

    def test_an_interrupted_install_leaves_no_inputs(self):
        def interrupted(install, runner, args, again=None):
            self.assertTrue(Path(args.settings).exists())
            raise KeyboardInterrupt
        self.run_setup(LOCAL, pipeline=interrupted)
        self.assertFalse(self.inputs.exists())

    def test_needs_a_terminal_no_other_option_and_no_finished_install(self):
        code, out, err = run_cli(["--runtime-dir", str(self.runtime), "install", "--interactive"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("terminal", err)
        with mock.patch.object(terminal_setup, "interactive", return_value=True):
            for option in (["--bank", "team-a"], ["--accept-bank-diff"], ["--reinstall"], ["--schedule"]):
                code, out, err = run_cli(["--runtime-dir", str(self.runtime), "install", "--interactive", *option],
                                         self.runner)
                self.assertEqual(code, 1, option)
                self.assertIn("--interactive takes no other option", err)
        self.assertEqual(self.install()[0], 0)
        with mock.patch.object(terminal_setup, "interactive", return_value=True):
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "install", "--interactive"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("an install already exists", err)

    def test_completes_a_bare_install_and_a_first_install_that_stopped(self):
        self.runtime.mkdir()
        (self.runtime / "settings.env").write_text("SYNEDARA_AI=off\n")
        (self.runtime / "state.json").write_text(json.dumps({"bare": True, "installed_version": "0"}))
        code, out, err, prompts, captured = self.run_setup(LOCAL)
        self.assertEqual(code, 0, err)
        self.assertFalse(captured["args"].reinstall)  # completing: the pipeline knows it from the state
        (self.runtime / "state.json").write_text("{}")  # a first install that stopped before it finished
        code, out, err, prompts, captured = self.run_setup(LOCAL)
        self.assertEqual(code, 0, err)
        self.assertTrue(captured["args"].reinstall)

    def real_install(self, answers, pull_fails=False):
        original = lifecycle.complete_secrets
        with mock.patch("synedara_cli.settings.local_api_url", return_value=f"http://127.0.0.1:{self.engine.port}"), \
                mock.patch.object(lifecycle, "complete_secrets",
                                  side_effect=lambda current, imported, access: original(
                                      current, {"SYNEDARA_TENANT_API_KEY": TOKEN}, access)):
            return self.run_setup(answers, pipeline=lifecycle.cmd_install_from_args)

    def test_the_answers_install_through_the_same_pipeline(self):
        failing = {"on": True}
        self.runner.on(lambda args: failing["on"] and args[:2] == ["docker", "compose"] and "pull" in args,
                       result(1, stderr="pull access denied"))
        code, out, err, prompts, captured = self.real_install(LOCAL)
        self.assertEqual(code, 1)
        self.assertIn("install stopped at: pulling images", err)
        self.assertIn("Next: fix it, then run `synedara install --interactive` again.", err)
        self.assertFalse(self.inputs.exists())
        failing["on"] = False
        code, out, err, prompts, captured = self.real_install(LOCAL)  # the next action works
        self.assertEqual(code, 0, err)
        self.assertEqual(read_env(self.runtime / "settings.env")["SYNEDARA_LAN_URL"],
                         "http://memory.synedara.test:8750")
        self.assertEqual([b["id"] for b in json.loads((self.runtime / "banks.json").read_text())], ["team-a"])
        self.assertIn("installed_version", json.loads((self.runtime / "state.json").read_text()))
        self.assertFalse(self.inputs.exists())


if __name__ == "__main__":
    unittest.main()
