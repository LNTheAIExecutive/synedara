"""LLM failover alerts (guide Phase 8): the watch reads the engine's log lines, opens and clears alerts per
member, sends them to Slack and keeps them for the Console, `check` and `status`."""
import contextlib
import io
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synedara_cli import alerts, core, main as cli, schedule
from synedara_cli.settings import Install, complete_secrets
from synedara_cli.util import SynedaraError, read_env, write_env

from .support import FakeRunner, has, result, runtime_dir, starts, write_settings

T0 = datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc)
STARTED = "2026-11-26T09:00:00.000000000Z"
HOOK = "https://hooks.slack.com/services/T000/B000/abcdefghijklmnop"
CODEX_KEY = "sk-live-secret-value-1234"
BANKS = [{"id": "test-a", "mission": "m"}]
MEMBER_LOGGER = "hindsight_api.engine.multi_llm"
ENGINE_LOGGER = "hindsight_api.engine.memory_engine"


def stamp(when):
    return when.strftime("%Y-%m-%dT%H:%M:%S.%f") + "123Z"


def line(when, level, logger, message):
    """One engine log record as `docker logs --timestamps` shows it (text format, config.py:5799)."""
    text = f"{when.strftime('%Y-%m-%d %H:%M:%S')},000 - {level} - {logger} - {message}"
    first, *rest = text.split("\n")
    return "\n".join([f"{stamp(when)} {first}"] + [f"{stamp(when)} {r}" for r in rest])


def failed(when, idx, provider, model, error, left=1):
    tail = f"; trying next member ({left} left)" if left else "; no members left"
    return line(when, "WARNING", MEMBER_LOGGER,
                f"LLM member {idx} ({provider}/{model}) failed on call: {error}; trying it last for 60s{tail}")


def recovered(when, idx, provider, model):
    return line(when, "INFO", MEMBER_LOGGER, f"LLM member {idx} ({provider}/{model}) recovered")


MODEL_GONE = ("HTTP 400 from https://chatgpt.com/backend-api/codex/responses: {\"detail\":\"The 'gpt-x' model is "
              "not supported when using Codex with a ChatGPT account.\"}")
TOKEN_GONE = ("Codex refresh_token is permanently invalid (error.code=refresh_token_invalidated). Run 'codex auth "
              "login' to re-authenticate.")
WEEKLY = "Claude Code reported an error: You've hit your weekly limit · resets Mon 9:00"


class Base(unittest.TestCase):
    ai = "on"

    def setUp(self):
        self.tmp = runtime_dir()
        self.runtime = Path(self.tmp.name)
        write_settings(self.runtime, {"SYNEDARA_AI": self.ai, "SYNEDARA_LLM_PROVIDER": "openai-codex",
                                      "SYNEDARA_BANKS": "test-a"}, BANKS)
        write_env(self.runtime / "engine-llm.env", {
            "HINDSIGHT_API_LLM_MODEL": "gpt-x", "HINDSIGHT_API_LLM_API_KEY": CODEX_KEY,
            "HINDSIGHT_API_LLM_STRATEGY": '{"mode":"failover"}', "HINDSIGHT_API_LLM_1_PROVIDER": "claude-code",
            "HINDSIGHT_API_LLM_1_MODEL": "claude-y"})
        self.install = Install(self.runtime)
        self.logs = []
        self.started = STARTED
        self.health = "healthy"
        self.sent = []
        self.post_error = None
        self.probe_rows = []
        patcher = mock.patch.object(alerts, "post_json", side_effect=self.post)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def post(self, url, payload, timeout):
        self.assertLessEqual(timeout, 30)
        if self.post_error:
            raise SynedaraError(self.post_error)
        self.sent.append((url, payload["text"]))

    def set_hook(self, url=HOOK):
        secrets = read_env(self.runtime / "secrets.env")
        write_env(self.runtime / "secrets.env", {**secrets, "SYNEDARA_ALERT_SLACK_WEBHOOK": url})

    def runner(self):
        def inspect(args, kwargs):
            return result(stdout=json.dumps([{"State": {"Status": "running", "StartedAt": self.started,
                                                        "Health": {"Status": self.health}}}]))

        def logs(args, kwargs):
            return result(stdout="", stderr="\n".join(self.logs) + ("\n" if self.logs else ""))

        def probe(args, kwargs):
            return result(stdout="".join("SYNEDARA-PROBE " + json.dumps(r) + "\n" for r in self.probe_rows))

        return FakeRunner([(starts("docker", "inspect", "synedara-engine"), inspect),
                           (starts("docker", "logs"), logs),
                           (has("docker", "exec", "-i", "synedara-engine"), probe)])

    def watch(self, at, runner=None):
        runner = runner or self.runner()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = alerts.watch(self.install, runner, now=at)
        self.out = out.getvalue() + err.getvalue()
        return code, runner

    def state(self):
        return json.loads((self.runtime / "alerts.json").read_text())

    def open_alerts(self):
        return self.state()["alerts"]


class ClassifyTest(unittest.TestCase):
    def test_each_kind(self):
        cases = {
            "auth": [TOKEN_GONE, "Codex authentication failed. Your OAuth token may have expired.\nRun 'codex auth "
                     "login' to re-authenticate.", "Auth error (HTTP 401), not retrying: invalid api key",
                     "Claude Code authentication failed: not logged in"],
            "model": [MODEL_GONE, "HTTP 404: {\"error\": {\"code\": \"model_not_found\"}}",
                      "The model `gpt-z` does not exist or you do not have access to it."],
            "quota": [WEEKLY, "Codex quota exhausted (openai-codex/gpt-x, scope=retain); retry at 2026-11-27T00:00",
                      "HTTP 429 from https://chatgpt.com/x: {\"error\":{\"type\":\"usage_limit_reached\"}}"],
            "network": ["Codex connection error after 4 attempts: ClientConnectorError: Cannot connect to host",
                        "Connection error after 4 attempts: ReadTimeout: timed out", "HTTP 503: upstream unavailable",
                        "HTTP 429: Rate limit reached for gpt-x in organization on requests per min. Try again in 2s."],
            "other": ["ValueError: unexpected response shape"],
        }
        for kind, texts in cases.items():
            for text in texts:
                with self.subTest(text):
                    self.assertEqual(alerts.classify(text), kind)

    def test_each_kind_has_a_fix_and_codex_logins_are_renewed_on_the_ai_page(self):
        for kind in alerts.KINDS:
            self.assertTrue(alerts.fix(kind, "openai"))
        self.assertIn("auth.json", alerts.fix("auth", "openai-codex"))
        self.assertIn("AI page", alerts.fix("auth", "openai-codex"))
        self.assertNotIn("auth.json", alerts.fix("auth", "anthropic"))
        self.assertIn("model", alerts.fix("model", "openai-codex"))


class WatchTest(Base):
    def test_one_failure_is_not_an_alert_three_in_the_window_are(self):
        self.logs = [failed(T0 - timedelta(minutes=3), 0, "openai-codex", "gpt-x", MODEL_GONE)]
        self.watch(T0)
        self.assertEqual(self.open_alerts(), {})
        self.logs += [failed(T0 + timedelta(minutes=1), 0, "openai-codex", "gpt-x", MODEL_GONE),
                      failed(T0 + timedelta(minutes=2), 0, "openai-codex", "gpt-x", MODEL_GONE)]
        self.watch(T0 + timedelta(minutes=5))
        alert = self.open_alerts()["openai-codex/gpt-x"]
        self.assertEqual(alert["kind"], "model")
        self.assertEqual(alert["role"], "primary")
        self.assertIn("calls go to the failover", alert["title"])
        self.assertIn("openai-codex/gpt-x", self.out)

    def test_failures_spread_wider_than_the_window_do_not_alert(self):
        for minutes in (0, 20, 40):
            self.logs.append(failed(T0 + timedelta(minutes=minutes), 0, "openai-codex", "gpt-x", MODEL_GONE))
            self.watch(T0 + timedelta(minutes=minutes, seconds=30))
        self.assertEqual(self.open_alerts(), {})

    def test_a_recovery_after_the_failures_clears_and_is_sent(self):
        self.set_hook()
        self.logs = [failed(T0 + timedelta(seconds=s), 0, "openai-codex", "gpt-x", TOKEN_GONE) for s in (1, 2, 3)]
        self.watch(T0 + timedelta(minutes=1))
        self.assertEqual(self.open_alerts()["openai-codex/gpt-x"]["kind"], "auth")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], HOOK)
        self.assertIn("auth.json", self.sent[0][1])
        self.logs.append(recovered(T0 + timedelta(minutes=2), 0, "openai-codex", "gpt-x"))
        self.watch(T0 + timedelta(minutes=5))
        self.assertEqual(self.open_alerts(), {})
        self.assertEqual(len(self.sent), 2)
        self.assertIn("resolved", self.sent[1][1].lower())

    def test_a_failover_members_quota_alerts_at_once_and_its_return_is_sent(self):
        self.set_hook()
        self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0)]
        self.watch(T0 + timedelta(minutes=1))
        alert = self.open_alerts()["claude-code/claude-y"]
        self.assertEqual((alert["kind"], alert["role"]), ("quota", "failover member"))
        self.logs.append(recovered(T0 + timedelta(minutes=3), 1, "claude-code", "claude-y"))
        self.watch(T0 + timedelta(minutes=6))
        self.assertEqual(self.open_alerts(), {})
        self.assertIn("quota", self.sent[-1][1].lower())

    def test_a_start_verification_failure_alerts_at_once(self):
        self.logs = [line(T0, "WARNING", ENGINE_LOGGER, f"LLM connection verification failed for 'default' config: "
                                                        f"RuntimeError: Codex LLM connection verification failed for "
                                                        f"gpt-x: {MODEL_GONE}. Server will start but LLM-dependent "
                                                        "operations may fail until the provider is available.")]
        self.watch(T0 + timedelta(minutes=1))
        alert = self.open_alerts()["openai-codex/gpt-x"]
        self.assertEqual((alert["kind"], alert["reason"]), ("model", "startup"))

    def test_a_failover_members_start_verification_failure_alerts(self):
        self.logs = [line(T0, "WARNING", MEMBER_LOGGER, "Failover LLM member claude-code/claude-y failed connection "
                                                        "verification: Failed to verify Claude Code connection: "
                                                        "Claude Code authentication failed: not logged in. It will be "
                                                        "tried at request time if the primary fails.")]
        self.watch(T0 + timedelta(minutes=1))
        self.assertEqual(self.open_alerts()["claude-code/claude-y"]["kind"], "auth")

    def test_codex_quota_at_start_alerts(self):
        self.logs = [line(T0, "WARNING", "hindsight_api.engine.providers.codex_llm",
                          "Codex LLM quota exhausted for gpt-x, continuing startup: HTTP 429 from https://x: {}")]
        self.watch(T0 + timedelta(minutes=1))
        self.assertEqual(self.open_alerts()["openai-codex/gpt-x"]["kind"], "quota")

    def test_a_multi_line_record_is_read_whole(self):
        error = "Codex authentication failed. Your OAuth token may have expired.\nRun 'codex auth login' to re-authenticate."
        self.logs = [failed(T0 + timedelta(seconds=s), 0, "openai-codex", "gpt-x", error) for s in (1, 2, 3)]
        self.watch(T0 + timedelta(minutes=1))
        alert = self.open_alerts()["openai-codex/gpt-x"]
        self.assertEqual(alert["kind"], "auth")
        self.assertIn("re-authenticate", alert["error"])

    def test_json_log_lines_are_read(self):
        def record(when):
            return stamp(when) + " " + json.dumps({"severity": "WARNING", "logger": MEMBER_LOGGER, "timestamp": "x",
                                                   "message": f"LLM member 0 (openai-codex/gpt-x) failed on call: "
                                                              f"{TOKEN_GONE}; trying next member (1 left)"})
        self.logs = [record(T0 + timedelta(seconds=s)) for s in (1, 2, 3)]
        self.watch(T0 + timedelta(minutes=1))
        self.assertIn("openai-codex/gpt-x", self.open_alerts())

    def test_lines_already_read_are_not_counted_again(self):
        self.logs = [failed(T0 + timedelta(seconds=s), 0, "openai-codex", "gpt-x", MODEL_GONE) for s in (1, 2)]
        self.watch(T0 + timedelta(minutes=1))
        _, runner = self.watch(T0 + timedelta(minutes=2))  # docker answers the same lines again
        self.assertEqual(self.open_alerts(), {})
        since = runner.commands("docker", "logs")[0]
        self.assertIn("--since", since)
        self.assertIn("--timestamps", since)

    def test_the_first_run_reads_only_the_window(self):
        _, runner = self.watch(T0)
        since = runner.commands("docker", "logs")[0]
        self.assertEqual(since[since.index("--since") + 1], (T0 - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"))

    def test_a_restart_clears_alerts_its_new_start_does_not_confirm(self):
        self.set_hook()
        self.logs = [failed(T0 + timedelta(seconds=s), 0, "openai-codex", "gpt-x", TOKEN_GONE) for s in (1, 2, 3)]
        self.watch(T0 + timedelta(minutes=1))
        self.started, self.logs = stamp(T0 + timedelta(minutes=2)), []
        self.health = "starting"
        self.watch(T0 + timedelta(minutes=3))
        self.assertIn("openai-codex/gpt-x", self.open_alerts())  # judged only once it is healthy
        self.health = "healthy"
        self.watch(T0 + timedelta(minutes=6))
        self.assertEqual(self.open_alerts(), {})
        self.assertIn("resolved", self.sent[-1][1].lower())

    def test_a_restart_whose_start_still_fails_keeps_the_alert_without_a_new_message(self):
        self.set_hook()
        self.logs = [failed(T0 + timedelta(seconds=s), 0, "openai-codex", "gpt-x", TOKEN_GONE) for s in (1, 2, 3)]
        self.watch(T0 + timedelta(minutes=1))
        self.started = stamp(T0 + timedelta(minutes=2))
        self.logs = [line(T0 + timedelta(minutes=3), "WARNING", ENGINE_LOGGER,
                          f"LLM connection verification failed for 'default' config: {TOKEN_GONE}. Server will start "
                          "but LLM-dependent operations may fail until the provider is available.")]
        self.watch(T0 + timedelta(minutes=5))
        self.assertIn("openai-codex/gpt-x", self.open_alerts())
        self.assertEqual(len(self.sent), 1)

    def test_the_recheck_runs_only_with_an_open_alert_and_clears_a_member_that_passes(self):
        self.set_hook()
        _, runner = self.watch(T0)
        self.assertEqual(runner.commands("docker", "exec"), [])  # no LLM call while nothing is wrong
        self.logs = [failed(T0 + timedelta(minutes=1), 1, "claude-code", "claude-y", WEEKLY, left=0)]
        _, runner = self.watch(T0 + timedelta(minutes=2))
        self.assertEqual(len(runner.commands("docker", "exec")), 1)
        _, runner = self.watch(T0 + timedelta(minutes=7))
        self.assertEqual(runner.commands("docker", "exec"), [])  # not before the recheck interval
        self.probe_rows = [{"slot": "default", "position": 1, "role": "member 1", "provider": "claude-code",
                            "model": "claude-y", "status": "ok", "error": ""}]
        _, runner = self.watch(T0 + timedelta(minutes=33))
        self.assertEqual(len(runner.commands("docker", "exec")), 1)
        self.assertEqual(self.open_alerts(), {})
        self.assertIn("quota", self.sent[-1][1].lower())

    def test_a_failed_slack_send_is_kept_shown_and_sent_next_time(self):
        self.set_hook()
        self.post_error = "timed out"
        self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0)]
        self.watch(T0 + timedelta(minutes=1))
        state = self.state()
        self.assertEqual(len(state["outbox"]), 1)
        self.assertFalse(state["delivery"]["ok"])
        self.assertIn("timed out", state["delivery"]["error"])
        self.assertIn("timed out", self.out)
        self.post_error = None
        self.watch(T0 + timedelta(minutes=6))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.state()["outbox"], [])
        self.assertTrue(self.state()["delivery"]["ok"])

    def test_without_a_webhook_nothing_is_sent_or_kept(self):
        self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0)]
        self.watch(T0 + timedelta(minutes=1))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.state()["outbox"], [])
        self.assertIn("claude-code/claude-y", self.open_alerts())

    def test_secret_values_never_reach_the_state_or_slack(self):
        self.set_hook()
        error = f"HTTP 401 from https://api.example.test: invalid key {CODEX_KEY}"
        self.logs = [failed(T0 + timedelta(seconds=s), 0, "openai-codex", "gpt-x", error) for s in (1, 2, 3)]
        self.watch(T0 + timedelta(minutes=1))
        self.assertNotIn(CODEX_KEY, (self.runtime / "alerts.json").read_text())
        self.assertNotIn(CODEX_KEY, json.dumps(self.sent))
        self.assertNotIn(CODEX_KEY, self.out)
        self.assertNotIn(HOOK, self.out)

    def test_the_state_file_is_private(self):
        self.watch(T0)
        self.assertEqual(os.stat(self.runtime / "alerts.json").st_mode & 0o777, 0o600)

    def test_an_unreadable_log_is_an_error_kept_for_the_banner(self):
        runner = self.runner()
        runner.on(starts("docker", "logs"), result(1, stderr="Cannot connect to the Docker daemon"))
        code, _ = self.watch(T0, runner)
        self.assertEqual(code, 1)
        self.assertIn("Docker daemon", self.state()["error"])
        self.assertIn("Docker daemon", self.out)

    def test_a_stopped_engine_is_recorded_not_read(self):
        runner = self.runner()
        runner.on(starts("docker", "inspect", "synedara-engine"), result(1, stderr="No such object"))
        code, _ = self.watch(T0, runner)
        self.assertEqual(code, 0)
        self.assertEqual(runner.commands("docker", "logs"), [])
        self.assertIn("not running", self.state()["note"])
        self.assertEqual(self.state()["last_run"], T0.isoformat(timespec="seconds"))

    def test_a_second_watch_returns_at_once(self):
        import fcntl
        fd = os.open(self.runtime / "alerts.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code, runner = self.watch(T0)
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])


class ReviewFindingsTest(Base):
    """Cases found in review: each would have sent a wrong message or hidden a failure."""

    def start_failed(self, when, config="default", error=TOKEN_GONE):
        return line(when, "WARNING", ENGINE_LOGGER, f"LLM connection verification failed for '{config}' config: "
                                                    f"{error}. Server will start but LLM-dependent operations may "
                                                    "fail until the provider is available.")

    def test_a_member_that_passes_the_restarted_start_clears_even_when_the_primary_fails(self):
        """v1.3.0 verifies every chain member at start, in parallel (memory_engine.py:1032-1074), so a member the
        new start does not report passed it."""
        self.set_hook()
        self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0)]
        self.watch(T0 + timedelta(minutes=1))
        self.started = stamp(T0 + timedelta(minutes=2))
        self.logs = [self.start_failed(T0 + timedelta(minutes=3), "default (openai-codex/gpt-x)")]
        self.watch(T0 + timedelta(minutes=5))
        self.assertEqual(list(self.open_alerts()), ["openai-codex/gpt-x"])
        self.assertTrue([text for _, text in self.sent if "resolved" in text and "claude-y" in text])

    def test_a_chain_members_start_failure_is_its_own_alert(self):
        self.logs = [self.start_failed(T0, "default (claude-code/claude-y)",
                                       "Claude Code authentication failed: not logged in"),
                     self.start_failed(T0, "default (openai-codex/gpt-x)", MODEL_GONE)]
        self.watch(T0 + timedelta(minutes=1))
        alerts_ = self.open_alerts()
        self.assertEqual((alerts_["claude-code/claude-y"]["role"], alerts_["claude-code/claude-y"]["kind"]),
                         ("failover member", "auth"))
        self.assertEqual((alerts_["openai-codex/gpt-x"]["role"], alerts_["openai-codex/gpt-x"]["kind"]),
                         ("primary", "model"))

    def test_an_operations_own_llm_and_a_start_timeout(self):
        llm = read_env(self.runtime / "engine-llm.env")
        write_env(self.runtime / "engine-llm.env", {**llm, "HINDSIGHT_API_RETAIN_LLM_PROVIDER": "anthropic",
                                                    "HINDSIGHT_API_RETAIN_LLM_MODEL": "claude-z",
                                                    "HINDSIGHT_API_RETAIN_LLM_1_PROVIDER": "groq",
                                                    "HINDSIGHT_API_RETAIN_LLM_1_MODEL": "llama"})
        self.logs = [self.start_failed(T0, "retain (anthropic/claude-z)", "no answer within 10s"),
                     self.start_failed(T0, "retain (groq/llama)", "no answer within 10s")]
        self.watch(T0 + timedelta(minutes=1))
        alerts_ = self.open_alerts()
        self.assertEqual((alerts_["anthropic/claude-z"]["role"], alerts_["anthropic/claude-z"]["kind"]),
                         ("retain", "network"))
        self.assertEqual(alerts_["groq/llama"]["role"], "failover member")

    def test_one_llm_has_one_alert_when_the_install_sets_no_model(self):
        llm = read_env(self.runtime / "engine-llm.env")
        del llm["HINDSIGHT_API_LLM_MODEL"]
        write_env(self.runtime / "engine-llm.env", llm)
        self.set_hook()
        self.logs = [self.start_failed(T0)]
        self.watch(T0 + timedelta(minutes=1))
        self.assertEqual(list(self.open_alerts()), ["config:default"])
        self.logs.append(failed(T0 + timedelta(minutes=2), 0, "openai-codex", "gpt-default", TOKEN_GONE))
        self.watch(T0 + timedelta(minutes=3))
        self.assertEqual(list(self.open_alerts()), ["openai-codex/gpt-default"])  # the same alert, now with its model
        self.started = stamp(T0 + timedelta(minutes=4))
        self.logs = [self.start_failed(T0 + timedelta(minutes=5))]
        self.watch(T0 + timedelta(minutes=6))
        self.assertEqual(list(self.open_alerts()), ["openai-codex/gpt-default"])
        self.logs = [recovered(T0 + timedelta(minutes=7), 0, "openai-codex", "gpt-default")]
        self.watch(T0 + timedelta(minutes=8))
        self.assertEqual(self.open_alerts(), {})
        self.assertEqual([("resolved" in text.lower()) for _, text in self.sent], [False, True])

    def test_failures_then_a_recovery_in_one_read_do_not_alert(self):
        self.set_hook()
        self.logs = [failed(T0 + timedelta(seconds=s), 0, "openai-codex", "gpt-x", TOKEN_GONE) for s in (1, 2, 3)]
        self.logs.append(recovered(T0 + timedelta(seconds=13), 0, "openai-codex", "gpt-x"))
        self.watch(T0 + timedelta(minutes=1))
        self.assertEqual(self.open_alerts(), {})
        self.assertEqual(self.sent, [])

    def test_a_quota_error_then_a_recovery_in_one_read_does_not_alert(self):
        self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0),
                     recovered(T0 + timedelta(seconds=20), 1, "claude-code", "claude-y")]
        self.watch(T0 + timedelta(minutes=1))
        self.assertEqual(self.open_alerts(), {})

    def test_a_single_rate_limit_does_not_alert(self):
        self.logs = [failed(T0, 0, "openai", "gpt-x", "HTTP 429: Rate limit reached for requests per min")]
        self.watch(T0 + timedelta(minutes=1))
        self.assertEqual(self.open_alerts(), {})

    def test_upstreams_doubled_cooldown_counts_failures_in_a_row(self):
        error = MODEL_GONE + "; trying it last for 240s"  # base 60 doubled twice: the third failure in a row
        self.logs = [line(T0, "WARNING", MEMBER_LOGGER, f"LLM member 0 (openai-codex/gpt-x) failed on call: "
                                                        f"{error}; trying next member (1 left)")]
        self.watch(T0 + timedelta(minutes=1))
        self.assertIn("openai-codex/gpt-x", self.open_alerts())

    def test_a_removed_webhooks_failure_is_forgotten(self):
        self.set_hook()
        self.post_error = "HTTP 404: no_service"
        self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0)]
        self.watch(T0 + timedelta(minutes=1))
        self.assertTrue(alerts.delivery_problems(self.install, self.state()))
        self.set_hook(HOOK + "-replaced")
        self.assertEqual(alerts.delivery_problems(self.install, self.state()), [])  # it was the old webhook's
        secrets = read_env(self.runtime / "secrets.env")
        del secrets["SYNEDARA_ALERT_SLACK_WEBHOOK"]
        write_env(self.runtime / "secrets.env", secrets)
        self.assertEqual(alerts.delivery_problems(self.install, self.state()), [])  # at once, before any watch
        self.watch(T0 + timedelta(minutes=6))
        self.assertNotIn("delivery", self.state())

    def test_dropped_messages_are_kept_for_check_and_the_banner(self):
        self.set_hook()
        self.post_error = "timed out"
        with mock.patch.object(alerts, "OUTBOX_MAX", 1):
            self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0),
                         failed(T0 + timedelta(seconds=1), 2, "gemini", "g-z", WEEKLY, left=0)]
            self.watch(T0 + timedelta(minutes=1))
        problems = alerts.delivery_problems(self.install, self.state())
        self.assertTrue(any("dropped" in p for p in problems), problems)

    def test_a_docker_failure_is_an_error_not_a_stopped_engine(self):
        runner = self.runner()
        runner.on(starts("docker", "inspect", "synedara-engine"),
                  result(1, stderr="permission denied while trying to connect to the Docker daemon socket"))
        code, _ = self.watch(T0, runner)
        self.assertEqual(code, 1)
        self.assertIn("permission denied", self.state()["error"])
        self.assertTrue(any(level == "FAIL" for level, _ in alerts.findings(self.install, self.install.settings(),
                                                                         now=T0)))

    def test_a_json_line_inside_a_text_record_stays_in_it(self):
        error = 'HTTP 401 from https://x:\n{"error": "invalid_api_key"}\nRun codex login again'
        self.logs = [failed(T0 + timedelta(seconds=s), 0, "openai-codex", "gpt-x", error) for s in (1, 2, 3)]
        self.watch(T0 + timedelta(minutes=1))
        self.assertEqual(self.open_alerts()["openai-codex/gpt-x"]["kind"], "auth")

    def test_the_recheck_gives_a_new_kind_its_title(self):
        self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0)]
        self.probe_rows = [{"slot": "default", "position": 1, "role": "member 1", "provider": "claude-code",
                            "model": "claude-y", "status": "failed", "error": "Claude Code authentication failed"}]
        self.watch(T0 + timedelta(minutes=1))
        alert = self.open_alerts()["claude-code/claude-y"]
        self.assertEqual(alert["kind"], "auth")
        self.assertNotIn("quota", alert["title"])

    def test_a_long_recheck_is_not_a_stopped_watch(self):
        self.install.save_state(schedule=True)
        self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0)]
        seen = {}
        runner = self.runner()

        def probe(args, kwargs):
            seen["saved"] = self.state()["last_run"]  # this run is on record while the recheck runs
            seen["running"] = alerts.watch_running(self.install)
            seen["findings"] = alerts.findings(self.install, self.install.settings(), now=T0 + timedelta(hours=2))
            return result(stdout="")
        runner.on(has("docker", "exec", "-i", "synedara-engine"), probe)
        self.watch(T0 + timedelta(minutes=1), runner)
        self.assertEqual(seen["saved"], (T0 + timedelta(minutes=1)).isoformat(timespec="seconds"))
        self.assertTrue(seen["running"])
        self.assertFalse([m for level, m in seen["findings"] if "has not run" in m])

    def test_status_shows_the_watch_with_the_stack_down(self):
        from synedara_cli import lifecycle
        self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0)]
        self.watch(T0 + timedelta(minutes=1))
        self.install.save_state(codex_logins=[""])  # the primary's Codex login, as an install records it
        runner = FakeRunner([(has("docker", "compose", "ps"), result(stdout=""))])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = lifecycle.cmd_status(self.install, runner, None)
        self.assertEqual(code, 1)
        self.assertIn("claude-code/claude-y", out.getvalue())

    def test_the_watchs_temp_file_is_not_a_change(self):
        (self.runtime / ".alerts.json.abc123").write_text("{}")
        self.assertNotIn(".alerts.json.abc123", core.fingerprint(self.install))
        self.assertIn("settings.env", core.fingerprint(self.install))


class AiOffTest(Base):
    ai = "off"

    def test_nothing_is_read_at_ai_off(self):
        code, runner = self.watch(T0)
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.state()["last_run"], T0.isoformat(timespec="seconds"))


class CommandTest(Base):
    def cli(self, *argv, runner=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--runtime-dir", str(self.runtime), *argv], runner=runner or self.runner())
        return code, out.getvalue() + err.getvalue()

    def hook_file(self, text=HOOK, mode=0o600):
        path = self.runtime / "hook.txt"
        path.write_text(text + "\n")
        os.chmod(path, mode)
        return path

    def test_the_webhook_is_set_and_cleared_as_a_logged_change(self):
        code, out = self.cli("alerts", "slack", "--webhook-file", str(self.hook_file()))
        self.assertEqual(code, 0, out)
        self.assertEqual(read_env(self.runtime / "secrets.env")["SYNEDARA_ALERT_SLACK_WEBHOOK"], HOOK)
        self.assertNotIn(HOOK, out)
        log = (self.runtime / "console" / "changes.jsonl").read_text()
        entry = json.loads(log.splitlines()[-1])
        self.assertEqual((entry["action"], entry["target"], entry["outcome"]), ("alerts", ["slack"], "ok"))
        self.assertIn("secrets.env", entry["changed"])
        self.assertNotIn(HOOK, log)
        code, out = self.cli("alerts", "slack", "--clear")
        self.assertEqual(code, 0, out)
        self.assertNotIn("SYNEDARA_ALERT_SLACK_WEBHOOK", read_env(self.runtime / "secrets.env"))
        self.assertIn("SYNEDARA_TENANT_API_KEY", read_env(self.runtime / "secrets.env"))

    def test_refusals(self):
        for text, mode, expected in ((HOOK, 0o644, "0600"), ("http://hooks.slack.com/services/x", 0o600, "https"),
                                     ("https://hooks.example.test/services/x", 0o600, "hooks.slack.com"),
                                     ("", 0o600, "empty")):
            with self.subTest(text=text, mode=mode):
                code, out = self.cli("alerts", "slack", "--webhook-file", str(self.hook_file(text, mode)))
                self.assertNotEqual(code, 0)
                self.assertIn(expected, out)
        self.assertNotIn("SYNEDARA_ALERT_SLACK_WEBHOOK", read_env(self.runtime / "secrets.env"))
        code, out = self.cli("alerts", "slack")
        self.assertNotEqual(code, 0)

    def test_only_setting_the_webhook_is_a_change(self):
        parser = cli.parser()
        self.assertTrue(core.is_change(parser.parse_args(["alerts", "slack", "--clear"])))
        for action in ("watch", "show", "test"):
            self.assertFalse(core.is_change(parser.parse_args(["alerts", action])), action)

    def test_a_test_message(self):
        code, out = self.cli("alerts", "test")
        self.assertNotEqual(code, 0)
        self.assertIn("no Slack webhook", out)
        self.set_hook()
        code, out = self.cli("alerts", "test")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.sent), 1)
        self.post_error = "HTTP 404: no_service"
        code, out = self.cli("alerts", "test")
        self.assertNotEqual(code, 0)
        self.assertIn("no_service", out)

    def test_show_and_status_list_open_alerts(self):
        self.logs = [failed(T0, 1, "claude-code", "claude-y", WEEKLY, left=0)]
        self.watch(T0 + timedelta(minutes=1))
        code, out = self.cli("alerts", "show")
        self.assertEqual(code, 0)
        self.assertIn("claude-code/claude-y", out)
        self.assertIn("quota", out)
        self.assertEqual(alerts.status_lines(self.install)[0].split()[0], "LLM")
        self.assertTrue(any("claude-code/claude-y" in text for text in alerts.status_lines(self.install)))

    def test_the_webhook_is_importable_at_install(self):
        merged = complete_secrets({}, {"SYNEDARA_ALERT_SLACK_WEBHOOK": HOOK}, "local")
        self.assertEqual(merged["SYNEDARA_ALERT_SLACK_WEBHOOK"], HOOK)
        with self.assertRaisesRegex(SynedaraError, "hooks.slack.com"):
            complete_secrets({}, {"SYNEDARA_ALERT_SLACK_WEBHOOK": "https://elsewhere.test/x"}, "local")


class CheckFindingsTest(Base):
    def test_open_alerts_fail_check_and_a_quota_warns(self):
        self.logs = [failed(T0 + timedelta(seconds=s), 0, "openai-codex", "gpt-x", TOKEN_GONE) for s in (1, 2, 3)]
        self.logs.append(failed(T0 + timedelta(seconds=4), 1, "claude-code", "claude-y", WEEKLY, left=0))
        self.watch(T0 + timedelta(minutes=1))
        found = alerts.findings(self.install, self.install.settings(), now=T0 + timedelta(minutes=2))
        levels = {message.split(":")[0]: level for level, message in found}
        self.assertEqual(levels["LLM primary openai-codex/gpt-x"], "FAIL")
        self.assertEqual(levels["LLM failover member claude-code/claude-y"], "WARNING")

    def test_a_scheduled_watch_that_stopped_running_fails_check(self):
        self.install.save_state(schedule=True)
        self.watch(T0)
        self.assertFalse([f for f in alerts.findings(self.install, self.install.settings(), now=T0 + timedelta(
            minutes=9)) if f[0] == "FAIL"])
        stale = alerts.findings(self.install, self.install.settings(), now=T0 + timedelta(minutes=30))
        self.assertTrue(any(level == "FAIL" and "has not run" in message for level, message in stale), stale)



class SettingsTest(Base):
    def test_the_watch_settings_are_validated(self):
        from synedara_cli.settings import validate
        settings = self.install.settings()
        validate(settings, BANKS)
        for key, value in (("SYNEDARA_SCHEDULE_WATCH", "99 * * * *"), ("SYNEDARA_ALERT_FAILURES", "0"),
                           ("SYNEDARA_ALERT_FAILURES", "three"), ("SYNEDARA_ALERT_WINDOW_MINUTES", "0"),
                           ("SYNEDARA_ALERT_WINDOW_MINUTES", "1441"), ("SYNEDARA_ALERT_RECHECK_MINUTES", "4")):
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(SynedaraError, key):
                    validate({**settings, key: value}, BANKS)


class ScheduleLineTest(Base):
    def test_the_watch_runs_with_guard_and_check(self):
        entries = schedule.lines(self.install, self.install.settings())
        self.assertEqual(len(entries), 3)
        watch = next(e for e in entries if " alerts watch " in e)
        self.assertTrue(watch.startswith("*/5 * * * * "))
        self.assertIn("--source schedule", watch)
        self.assertIn("watch.log", watch)
        self.assertTrue(watch.endswith(schedule.marker(self.install)))


if __name__ == "__main__":
    unittest.main()
