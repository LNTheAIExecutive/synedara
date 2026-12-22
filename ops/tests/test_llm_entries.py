"""Every LLM of the AI forms as an entry (SYN-49 AC-3, AC-4, AC-5, AC-8): the provider catalogue, what each
provider needs, the one validation the AI page, the wizard and the terminal setup share, and the draft that keeps
typed credentials and fetched model lists on the server."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synedara_console import llm_entries as entries

ROWS = [{"name": n, "requires_key": k, "default_model": d} for n, k, d in (
    ("openai", True, "gpt-4o-mini"), ("anthropic", True, "claude-haiku-4-5"), ("ollama", False, "gemma3:12b"),
    ("openai-codex", False, "gpt-5"), ("claude-code", False, "sonnet"), ("volcano", True, "doubao"),
    ("chatgpt", False, "gpt-5"), ("bedrock", False, "x"), ("mock", False, "m"), ("none", False, None),
    ("brand-new", True, "n1"), ("litellm", False, "gpt-4o-mini"), ("groq", True, "llama"),
    ("antigravity", False, "gemini-3.8-flash-low"))]
AUTH = json.dumps({"tokens": {"access_token": "a", "refresh_token": "r"}})


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.install = SimpleNamespace(runtime=Path(tmp.name) / "rt")
        self.draft = entries.Draft(self.install, "ai-draft.json")

    def ctx(self, stored=None, primary="openai", logins=(), new=()):
        return entries.Context(ROWS, stored or {}, primary, logins, self.draft, new)

    def check(self, form, **ctx):
        return entries.check({"provider": "openai", "model": "gpt-4o-mini", "api_key": "k", **form}, self.ctx(**ctx))


class CatalogTest(unittest.TestCase):
    def test_providers_are_grouped_and_the_ones_without_a_console_sign_in_are_not_offered(self):
        offered, refused = entries.catalog(ROWS)
        names = {g: [p for p, *_ in items] for g, items in offered.items()}
        self.assertEqual(names["key"], ["anthropic", "groq", "openai", "volcano"])
        self.assertEqual(names["local"], ["ollama"])
        self.assertEqual(names["login"], ["claude-code", "openai-codex"])
        self.assertEqual(names["router"], ["litellm"])
        self.assertEqual(names["other"], ["brand-new"])  # a new engine provider needs no Console change
        self.assertEqual(sorted(p for p, *_ in refused), ["antigravity", "bedrock", "chatgpt", "mock", "none"])
        self.assertTrue(all(why for *_, why in refused))

    def test_the_select_has_a_group_per_need_and_never_offers_mock_or_none(self):
        html = entries.provider_select("", "openai", ROWS)
        for label in ("API key:", "Subscription login:", "Model on your own machine:", "Router:", "Other:"):
            self.assertIn(f'label="{label}', html)
        self.assertNotIn('value="mock"', html)
        self.assertNotIn('value="none"', html)
        self.assertIn('value="ollama" data-needs="base list"', html)
        self.assertIn('value="openai-codex" data-needs="codex base?"', html)  # no model list to fetch
        self.assertIn('value="claude-code" data-needs="token"', html)
        note = entries.not_offered_note(ROWS)
        self.assertIn("bedrock", note)
        self.assertIn("Cloud account", note)


class EntryNamesTest(unittest.TestCase):
    def test_settings_of_each_entry(self):
        self.assertEqual(entries.prefix(""), "HINDSIGHT_API_LLM_")
        self.assertEqual(entries.prefix("default-2"), "HINDSIGHT_API_LLM_2_")
        self.assertEqual(entries.prefix("retain"), "HINDSIGHT_API_RETAIN_LLM_")
        self.assertEqual(entries.prefix("retain-1"), "HINDSIGHT_API_RETAIN_LLM_1_")
        self.assertEqual(entries.prefix("vision"), "HINDSIGHT_API_VLM_")
        self.assertEqual([entries.codex_key(i) for i in ("", "default-2", "retain-1", "retain", "vision")],
                         ["", "2", "RETAIN_1", None, None])
        for bad in ("vision-1", "default", "nothing", "retain-0"):
            with self.assertRaises(entries.SynedaraError):
                entries.parse_id(bad)

    def test_owned_keys(self):
        for key in ("HINDSIGHT_API_LLM_MODEL", "HINDSIGHT_API_LLM_2_API_KEY", "HINDSIGHT_API_RETAIN_LLM_BASE_URL",
                    "HINDSIGHT_API_VLM_PROVIDER", "HINDSIGHT_API_LLM_1_CODEX_HOME"):
            self.assertTrue(entries.owned(key), key)
        for key in ("HINDSIGHT_API_LLM_STRATEGY", "HINDSIGHT_API_LLM_1_TIMEOUT", "HINDSIGHT_API_LLM_MAX_CONCURRENT"):
            self.assertFalse(entries.owned(key), key)

    def test_entries_of_a_settings_file(self):
        env = {"HINDSIGHT_API_LLM_MODEL": "m", "HINDSIGHT_API_LLM_1_PROVIDER": "ollama",
               "HINDSIGHT_API_LLM_3_PROVIDER": "ollama",  # after a gap: upstream never reads it
               "HINDSIGHT_API_RETAIN_LLM_MODEL": "r", "HINDSIGHT_API_VLM_PROVIDER": "openai",
               "HINDSIGHT_API_LLM_1_API_KEY": "k1", "HINDSIGHT_API_LLM_STRATEGY": "{}"}
        self.assertEqual(entries.ids_in(env), ["", "default-1", "retain", "vision"])
        form, rest = entries.form_from_env(env, "openai")
        self.assertEqual(form["entries"], "default-1,retain,vision")
        self.assertEqual(form["default-1-api_key"], "k1")
        self.assertEqual(form["model"], "m")
        self.assertEqual(rest, {"HINDSIGHT_API_LLM_STRATEGY": "{}"})

    def test_only_the_last_member_of_a_chain_can_be_removed(self):
        ids = ["", "default-1", "default-2", "retain"]
        self.assertEqual([entries.removable(i, ids) for i in ids], [False, False, True, True])
        self.assertIn(("default-3", "Default: failover member 3"), entries.addable(ids))
        self.assertNotIn("retain", [i for i, _ in entries.addable(ids)])
        self.assertIn("retain-1", [i for i, _ in entries.addable(ids)])


class CheckTest(Base):
    def test_a_complete_primary(self):
        env, codex, errors = self.check({})
        self.assertEqual(errors, {})
        self.assertEqual(env, {"HINDSIGHT_API_LLM_MODEL": "gpt-4o-mini", "HINDSIGHT_API_LLM_API_KEY": "k"})

    def test_what_each_provider_needs(self):
        cases = [({"model": ""}, "model", "gpt-4o-mini"),
                 ({"api_key": ""}, "api_key", "needs a credential"),
                 ({"provider": "ollama", "model": "gemma3:12b"}, "base_url", "needs its base URL"),
                 ({"provider": "volcano", "model": "d"}, "base_url", "needs its base URL"),
                 ({"provider": "claude-code", "model": "sonnet", "api_key": ""}, "api_key", "claude setup-token"),
                 ({"provider": "openai-codex", "model": "gpt-5"}, "codex_auth", "Codex login"),
                 ({"provider": "chatgpt"}, "provider", "not offered here"),
                 ({"provider": "mock"}, "provider", "not offered here"),
                 ({"provider": "no-such"}, "provider", "not offered by the engine"),
                 ({"base_url": "ftp://x"}, "base_url", "expected http"),
                 ({"base_url": "http://user:pw@host/v1"}, "base_url", "without a query or a login"),
                 ({"base_url": "http://host/v1?key=pw"}, "base_url", "without a query or a login"),
                 ({"base_url": "http://localhost:11434/v1"}, "base_url", "engine's own container"),
                 ({"base_url": "http://127.0.0.1:1234"}, "base_url", "engine's own container"),
                 ({"base_url": "http://[::1]:1234"}, "base_url", "engine's own container"),
                 ({"provider": "claude-code", "model": "sonnet", "base_url": "http://192.0.2.5"},
                  "base_url", "takes no base URL")]
        for form, field, text in cases:
            env, codex, errors = self.check(form)
            self.assertIn(field, errors, form)
            self.assertIn(text, errors[field], form)
            self.assertNotIn("pw", json.dumps(errors).replace("expected", ""), form)

    def test_keyless_and_base_url_providers_complete(self):
        env, _, errors = self.check({"base_url": "https://proxy.example/v1"})
        self.assertEqual((errors, env["HINDSIGHT_API_LLM_BASE_URL"]), ({}, "https://proxy.example/v1"))  # a proxy
        env, _, errors = self.check({"provider": "ollama", "model": "gemma3:12b", "api_key": "",
                                     "base_url": "http://192.0.2.5:11434/v1"})
        self.assertEqual(errors, {})
        self.assertEqual(env["HINDSIGHT_API_LLM_BASE_URL"], "http://192.0.2.5:11434/v1")
        env, codex, errors = self.check({"provider": "openai-codex", "model": "gpt-5", "codex_auth": AUTH})
        self.assertEqual((errors, codex), ({}, {"": AUTH}))
        env, codex, errors = self.check({"provider": "openai-codex", "model": "gpt-5"}, logins=[""])
        self.assertEqual(errors, {})  # the stored login stays

    def test_a_stored_credential_belongs_to_its_provider(self):
        stored = {"HINDSIGHT_API_LLM_API_KEY": "the-openai-key"}
        env, _, errors = self.check({"api_key": ""}, stored=stored)
        self.assertEqual(env["HINDSIGHT_API_LLM_API_KEY"], "the-openai-key")
        env, _, errors = self.check({"provider": "anthropic", "model": "claude-haiku-4-5", "api_key": ""},
                                    stored=stored)
        self.assertIn("api_key", errors)
        self.assertNotIn("HINDSIGHT_API_LLM_API_KEY", env)

    def test_a_typed_credential_is_kept_in_the_draft_for_its_provider_only(self):
        self.draft.keep("", "anthropic", {"api_key": "typed-before", "codex_auth": ""})
        mode = stat.S_IMODE(os.stat(self.draft.path).st_mode)
        self.assertEqual(mode, 0o600)
        env, _, errors = self.check({"provider": "anthropic", "model": "claude-haiku-4-5", "api_key": ""})
        self.assertEqual((errors, env["HINDSIGHT_API_LLM_API_KEY"]), ({}, "typed-before"))
        env, _, errors = self.check({"api_key": ""})
        self.assertIn("api_key", errors)  # typed for anthropic, not for openai

    def test_an_old_draft_is_ignored(self):
        self.draft.keep("", "openai", {"api_key": "old"})
        with mock.patch.object(entries.time, "time", return_value=entries.time.time() + entries.DRAFT_SECONDS + 1):
            self.assertIsNone(self.draft.secret("", "openai", "api_key"))

    def test_a_model_outside_the_fetched_list_is_refused_with_the_closest(self):
        self.draft.save_models("", "openai", "", [{"id": "gpt-4o-mini", "name": ""}, {"id": "gpt-4o", "name": ""}])
        env, _, errors = self.check({"model": "gpt-4o-mni"})
        self.assertIn("closest: gpt-4o-mini", errors["model"])
        self.assertIn("fetch the list again", errors["model"])
        self.assertEqual(self.check({"model": "gpt-4o"})[2], {})
        self.assertEqual(self.check({"model": "x", "base_url": "https://proxy.test/v1"})[2], {})  # another list

    def test_members_and_per_operation_llms_have_their_own_fields(self):
        form = {"entries": "default-1,retain,retain-1,vision",
                "default-1-provider": "anthropic", "default-1-model": "claude-haiku-4-5", "default-1-api_key": "ak",
                "retain-provider": "", "retain-model": "gpt-4o",
                "retain-1-provider": "ollama", "retain-1-model": "gemma3:12b",
                "retain-1-base_url": "http://192.0.2.5:11434",
                "vision-provider": "anthropic", "vision-model": "claude-haiku-4-5", "vision-api_key": "vk"}
        env, codex, errors = self.check(form)
        self.assertEqual(errors, {})
        self.assertEqual(env["HINDSIGHT_API_LLM_1_API_KEY"], "ak")
        self.assertEqual(env["HINDSIGHT_API_RETAIN_LLM_MODEL"], "gpt-4o")
        self.assertNotIn("HINDSIGHT_API_RETAIN_LLM_PROVIDER", env)  # as the default LLM
        self.assertEqual(env["HINDSIGHT_API_RETAIN_LLM_1_BASE_URL"], "http://192.0.2.5:11434")
        self.assertEqual(env["HINDSIGHT_API_VLM_API_KEY"], "vk")
        env, codex, errors = self.check({**form, "vision-api_key": ""})
        self.assertIn("vision-api_key", errors)  # another provider than the one it would inherit from
        env, codex, errors = self.check({**form, "default-1-provider": ""})
        self.assertIn("default-1-provider", errors)

    def test_codex_logins_where_the_engine_reads_them(self):
        form = {"entries": "default-1,retain", "default-1-provider": "openai-codex", "default-1-model": "gpt-5",
                "default-1-codex_auth": AUTH, "retain-provider": "openai-codex", "retain-model": "gpt-5"}
        env, codex, errors = self.check(form)
        self.assertEqual(codex, {"1": AUTH})
        self.assertIn("primary LLM's Codex login", errors["retain-provider"])
        env, codex, errors = self.check({**form, "default-1-codex_auth": "", "entries": "default-1"}, logins=["1"],
                                        new=["default-1"])
        self.assertIn("default-1-codex_auth", errors)  # a new member never takes an old member's login

    def test_without_the_provider_list_nothing_is_checked(self):
        ctx = entries.Context(None, {}, "", [], self.draft)
        self.assertIn("provider list", entries.check({"provider": "openai"}, ctx)[2]["provider"])


class InheritanceTest(Base):
    """Review findings: a per-operation LLM takes what it does not set from the default LLM
    (memory_engine.py:3062-3125); a credential or address belongs to the provider it is used with."""

    def test_an_inheriting_key_does_not_follow_a_new_default_provider(self):
        stored = {"HINDSIGHT_API_LLM_API_KEY": "sk-openai", "HINDSIGHT_API_RETAIN_LLM_API_KEY": "sk-openai-retain",
                  "HINDSIGHT_API_RETAIN_LLM_MODEL": "gpt-4o"}
        form = {"entries": "retain", "retain-provider": "", "retain-model": "gpt-4o"}
        env, _, errors = self.check(form, stored=stored)
        self.assertEqual(env["HINDSIGHT_API_RETAIN_LLM_API_KEY"], "sk-openai-retain")  # unchanged: kept
        env, _, errors = self.check({**form, "provider": "anthropic", "model": "claude-haiku-4-5", "api_key": "ak"},
                                    stored=stored)
        self.assertNotIn("HINDSIGHT_API_RETAIN_LLM_API_KEY", env)  # never an openai key for anthropic

    def test_an_own_provider_does_not_take_the_default_address(self):
        form = {"provider": "groq", "model": "llama", "entries": "retain", "retain-provider": "anthropic",
                "retain-model": "claude-haiku-4-5", "retain-api_key": "ak"}
        errors = self.check(form)[2]
        self.assertIn("https://api.groq.com/openai/v1", errors["retain-base_url"])  # groq's own default
        self.assertEqual(self.check({**form, "retain-base_url": "https://api.anthropic.com"})[2], {})
        claude = {"provider": "ollama", "model": "m", "api_key": "", "base_url": "http://192.0.2.5:11434/v1",
                  "entries": "retain", "retain-provider": "claude-code", "retain-model": "sonnet",
                  "retain-api_key": "token"}
        self.assertEqual(self.check(claude)[2], {})  # claude-code takes no address at all

    def test_an_inheriting_llm_may_leave_its_model_to_the_default(self):
        env, _, errors = self.check({"entries": "retain", "retain-provider": "", "retain-model": "",
                                     "retain-base_url": "https://proxy.example/v1"})
        self.assertEqual(errors, {})
        self.assertEqual(env["HINDSIGHT_API_RETAIN_LLM_BASE_URL"], "https://proxy.example/v1")

    def test_a_provider_set_on_the_command_line_is_kept_but_not_offered_anew(self):
        stored = {"HINDSIGHT_API_LLM_1_PROVIDER": "bedrock", "HINDSIGHT_API_LLM_1_MODEL": "m"}
        form = {"entries": "default-1", "default-1-provider": "bedrock", "default-1-model": "m"}
        self.assertEqual(self.check(form, stored=stored)[2], {})
        self.assertIn("not offered here", self.check(form)[2]["default-1-provider"])  # a new choice
        self.assertIn('bedrock (kept as set; not offered for a new choice)',
                      entries.provider_select("default-1", "bedrock", ROWS))

    def test_a_field_not_sent_keeps_its_stored_value_for_the_same_provider(self):
        stored = {"HINDSIGHT_API_LLM_BASE_URL": "https://chatgpt.example/backend"}
        form = {"provider": "openai-codex", "model": "gpt-5", "api_key": ""}
        env, _, errors = self.check(form, stored=stored, primary="openai-codex", logins=[""])
        self.assertEqual((errors, env["HINDSIGHT_API_LLM_BASE_URL"]), ({}, "https://chatgpt.example/backend"))
        env, _, errors = self.check({**form, "provider": "openai", "model": "gpt-4o-mini", "api_key": "k"},
                                    stored=stored, primary="openai-codex")
        self.assertNotIn("HINDSIGHT_API_LLM_BASE_URL", env)  # another provider: not carried over

    def test_a_typed_key_of_an_inheriting_llm_is_kept_for_the_corrected_form(self):
        form = {"provider": "openai", "model": "gpt-4o-mini", "entries": "retain", "retain-provider": "",
                "retain-api_key": "typed-retain"}
        entries.keep_typed(form, self.ctx())
        self.assertEqual(self.draft.secret("retain", "openai", "api_key"), "typed-retain")

    def test_the_draft_lasts_from_its_last_change_and_an_abandoned_one_is_swept(self):
        now = entries.time.time()
        with mock.patch.object(entries.time, "time", return_value=now):
            self.draft.keep("", "openai", {"api_key": "first"})
        with mock.patch.object(entries.time, "time", return_value=now + entries.DRAFT_SECONDS - 10):
            self.draft.keep("default-1", "ollama", {"api_key": "second"})
        with mock.patch.object(entries.time, "time", return_value=now + entries.DRAFT_SECONDS + 10):
            self.assertEqual(self.draft.secret("", "openai", "api_key"), "first")  # still in use
            self.draft.sweep()
            self.assertTrue(self.draft.path.exists())
        with mock.patch.object(entries.time, "time", return_value=now + 3 * entries.DRAFT_SECONDS):
            self.draft.sweep()
        self.assertFalse(self.draft.path.exists())


class ReworkTest(Base):
    def test_add_and_remove_keep_typed_credentials_on_the_server(self):
        form = {"provider": "openai", "model": "gpt-4o-mini", "api_key": "typed-key", "entries": "", "add": "default-1"}
        form, errors = entries.rework(form, "add", self.ctx())
        self.assertEqual((form["entries"], form["new"]), ("default-1", "default-1"))
        self.assertEqual(self.draft.secret("", "openai", "api_key"), "typed-key")
        form, errors = entries.rework({**form, "default-1-provider": "ollama"}, "remove:default-1", self.ctx())
        self.assertEqual((form["entries"], form["new"]), ("", ""))

    def test_fetch_keeps_the_list_and_says_why_it_failed(self):
        listed = [{"id": "gpt-4o", "name": ""}]
        form = {"provider": "openai", "model": "", "api_key": "typed-key", "entries": ""}
        with mock.patch.object(entries.models, "fetch", return_value=listed) as fetch:
            form, errors = entries.rework(form, "fetch:", self.ctx())
        fetch.assert_called_once_with("openai", "typed-key", "")
        self.assertEqual(errors, {})
        self.assertEqual(self.draft.models("", "openai", "")["models"], listed)
        with mock.patch.object(entries.models, "fetch", side_effect=entries.SynedaraError("refused the credential")):
            form, errors = entries.rework(form, "fetch:", self.ctx())
        self.assertIn("refused", errors["model"])
        form, errors = entries.rework({**form, "provider": "openai-codex"}, "fetch:", self.ctx())
        self.assertIn("type the model", errors["model"])
        with mock.patch.object(entries.models, "fetch") as fetch:
            form, errors = entries.rework({**form, "provider": "openai", "base_url": "http://user:s3cret@host/v1"},
                                          "fetch:", self.ctx())
        fetch.assert_not_called()  # checked as on saving, before any request
        self.assertNotIn("s3cret", errors["model"])


if __name__ == "__main__":
    unittest.main()
