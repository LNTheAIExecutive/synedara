"""LLM failover alerts (guide Phase 8): `synedara alerts watch|show|test|slack`.

The watch runs from the operator's crontab every few minutes. It reads the engine container's log since its
last run, finds upstream's own lines for a failing, recovering or unverified LLM (engine/multi_llm.py:228-243,
268-289, engine/memory_engine.py:1032-1074, engine/providers/codex_llm.py:588 at v1.3.0), keeps one alert per
member in <runtime>/alerts.json (0600) and sends each opened and cleared alert to Slack. It is a reading
command: no install lock and no change log entry; a lock of its own keeps two watches apart.
"""
import fcntl
import hashlib
import json
import os
import re
import socket
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from . import cron
from .settings import SECRET_NAME, WEBHOOK_KEY, check_webhook
from .stack import ENGINE
from .util import SynedaraError, info, read_env, warn, write_text_atomic

KINDS = ("auth", "model", "quota", "network", "other")
KIND_LABELS = {"auth": "login or token refused", "model": "model not supported or withdrawn",
               "quota": "quota or usage limit exhausted", "network": "network or temporary error",
               "other": "other error"}
SEND_TIMEOUT = 10
INSPECT_TIMEOUT = 30
LOG_TIMEOUT = 60
OUTBOX_MAX = 100
ERROR_MAX = 300
STALE_RUNS = 3  # check fails when the scheduled watch missed this many runs
MAX_COOLDOWN_SECONDS = 3600  # upstream's cap (multi_llm.py:54)
# Classification of upstream's error texts, in this order (quota first: a usage-limit body may name the model). A
# 429 or rate limit without a usage limit or quota is temporary (network), so it needs the threshold.
PATTERNS = (
    ("quota", re.compile(r"usage.?limit|quota|weekly limit|limit\b.{0,20}\bresets|insufficient_quota|"
                         r"resource.?exhausted", re.IGNORECASE | re.DOTALL)),
    ("auth", re.compile(r"\b40[13]\b|unauthori[sz]ed|forbidden|authenticat|auth error|api.?key|refresh_token|"
                        r"access_token|oauth|log ?in\b|credential|permission denied", re.IGNORECASE | re.DOTALL)),
    ("model", re.compile(r"\bmodel\b.{0,60}\b(not (found|supported|available)|does not exist|unsupported|deprecated|"
                         r"withdrawn|unknown|invalid)|model_not_found|unsupported model|\b404\b",
                         re.IGNORECASE | re.DOTALL)),
    ("network", re.compile(r"time[d ]?out|no answer within|connect(ion)? ?(error|reset|refused|aborted)|connector|"
                           r"network|"
                           r"temporar|unavailable|overloaded|\b50[0234]\b|name or service not known|dns|"
                           r"\b429\b|rate.?limit",
                           re.IGNORECASE | re.DOTALL)),
)
DOCKER_LINE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z ?(.*)$", re.DOTALL)
TEXT_RECORD = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} - (DEBUG|INFO|WARNING|ERROR|CRITICAL) - (\S+) - (.*)$",
                         re.DOTALL)
FAILED = re.compile(r"^LLM member (\d+) \(([^/()]+)/(.*?)\) failed on \w+: (.*?)(?:; trying it last for (\d+)s)?"
                    r"(?:; trying next member \(\d+ left\)|; no members left)$", re.DOTALL)
RECOVERED = re.compile(r"^LLM member (\d+) \(([^/()]+)/(.*?)\) recovered$", re.DOTALL)
MEMBER_START = re.compile(r"^Failover LLM member ([^/]+)/(.*?) failed connection verification: (.*)\. It will be "
                          r"tried at request time if the primary fails\.$", re.DOTALL)
START = re.compile(r"^LLM connection verification failed for '(.+?)' config: (.*)\. Server will start but "
                   r"LLM-dependent operations may fail until the provider is available\.$", re.DOTALL)
# A chain is verified member by member at start, each named "<operation> (<provider>/<model>)" (memory_engine.py:1064).
START_MEMBER = re.compile(r"^(.+?) \(([^/()]+)/(.*)\)$", re.DOTALL)
CODEX_QUOTA = re.compile(r"^Codex LLM quota exhausted for (.*?), continuing startup: (.*)$", re.DOTALL)
# The operations whose LLM the engine verifies at start (memory_engine.py:6566-6575) and their settings.
OPERATIONS = {"default": "HINDSIGHT_API_LLM_", "retain": "HINDSIGHT_API_RETAIN_LLM_",
              "reflect": "HINDSIGHT_API_REFLECT_LLM_", "consolidation": "HINDSIGHT_API_CONSOLIDATION_LLM_",
              "mental model refresh": "HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_"}


def classify(text):
    for kind, pattern in PATTERNS:
        if pattern.search(text or ""):
            return kind
    return "other"


def fix(kind, provider):
    """What the operator does, in the Console, for an error of this kind."""
    provider = (provider or "").lower()
    if kind == "auth":
        if "codex" in provider:
            return ("Renew the Codex login: run `codex login` on a machine with a browser, then upload its auth.json "
                    "for this LLM on the Console's AI page.")
        if provider == "claude-code":
            return "Create a new Claude long-lived token (`claude setup-token`) and set it on the Console's AI page."
        return "Replace this LLM's API key on the Console's AI page."
    if kind == "model":
        return "Choose a model the provider still offers for this LLM on the Console's AI page."
    if kind == "quota":
        return ("Wait for the limit to reset, or raise the plan's limit; meanwhile calls go to the other members. "
                "The alert clears when the LLM answers again.")
    if kind == "network":
        return ("Check this server's internet connection and the provider's status page; the alert clears when the "
                "LLM answers again.")
    return "Test the LLMs on the Console's AI page; the error above is the provider's own text."


# --- time ------------------------------------------------------------------------------------

def iso(when):
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(text):
    return datetime.fromisoformat(text)


def docker_time(text):
    """(UTC datetime to the second, nanoseconds) of a Docker RFC3339Nano timestamp, for ordering."""
    match = DOCKER_LINE.match(text + " ")
    if not match:
        return None
    seconds = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    return seconds, int((match.group(2) or "0").ljust(9, "0"))


# --- state -----------------------------------------------------------------------------------

def state_file(install):
    return install.runtime / "alerts.json"


def load(install):
    """The watch's state; an empty one before the first run. An unreadable file raises."""
    path = state_file(install)
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        state = {}
    except ValueError as e:
        raise SynedaraError(f"{path} is unreadable: {e}")
    if not isinstance(state, dict):
        raise SynedaraError(f"{path} is unreadable: not an object")
    for key, empty in (("alerts", {}), ("failures", {}), ("outbox", [])):
        state.setdefault(key, empty)
    return state


def save(install, state):
    write_text_atomic(state_file(install), json.dumps(state, indent=2, sort_keys=True) + "\n", 0o600)


class Redactor:
    """Every credential value of the install (secrets.env, and the credential-named settings of engine-llm.env
    and engine.env) is replaced before an error text is kept, printed or sent."""

    def __init__(self, install):
        values = list(install.secrets().values())
        for path in (install.llm_env_file, install.engine_env_file):
            values += [v for k, v in read_env(path).items() if SECRET_NAME.search(k)]
        self.values = sorted({v for v in values if v and len(v) >= 6}, key=len, reverse=True)

    def __call__(self, text):
        text = str(text or "")
        for value in self.values:
            text = text.replace(value, "<redacted>")
        return text[:ERROR_MAX]


# --- reading the engine's log ----------------------------------------------------------------

def records(text, after=None):
    """[(docker time text, logger, level, message)] of the engine's log, oldest first. A text record's
    continuation lines (no log prefix) join it; JSON lines (HINDSIGHT_API_LOG_FORMAT=json) are read too. Lines at
    or before `after` (a Docker timestamp) are left out."""
    stamped = []
    for raw in text.splitlines():
        match = DOCKER_LINE.match(raw)
        if match:
            stamped.append((docker_time(raw), match.group(1) + "." + (match.group(2) or "0") + "Z", match.group(3)))
    stamped.sort(key=lambda item: item[0])  # stdout and stderr arrive as two streams
    limit = docker_time(after) if after else None
    found = []
    for when, stamp_text, body in stamped:
        record = None
        if body.startswith("{"):  # upstream's JsonFormatter (config.py:2285-2327); any other JSON is text
            try:
                data = json.loads(body)
            except ValueError:
                data = None
            if isinstance(data, dict) and {"severity", "message", "logger"} <= set(data):
                record = (str(data["logger"]), str(data["severity"]), str(data["message"]))
        if record is None:
            text_match = TEXT_RECORD.match(body)
            if text_match:
                record = (text_match.group(2), text_match.group(1), text_match.group(3))
        if record is None:
            if found:  # a continuation line of the record before it
                time_text, logger, level, message = found[-1]
                found[-1] = (time_text, logger, level, message + "\n" + body)
            continue
        found.append((stamp_text, *record))
    return [item for item in found if limit is None or docker_time(item[0]) > limit]


def events(found):
    """(time text, event, fields) for the lines the watch acts on."""
    result = []
    for when, logger, _, message in found:
        if logger.endswith("engine.multi_llm"):
            match = FAILED.match(message)
            if match:
                result.append((when, "failed", {"idx": int(match.group(1)), "provider": match.group(2),
                                                "model": match.group(3), "error": match.group(4),
                                                "cooldown": int(match.group(5)) if match.group(5) else None}))
                continue
            match = RECOVERED.match(message)
            if match:
                result.append((when, "recovered", {"idx": int(match.group(1)), "provider": match.group(2),
                                                   "model": match.group(3)}))
                continue
            match = MEMBER_START.match(message)
            if match:
                result.append((when, "start_member", {"provider": match.group(1), "model": match.group(2),
                                                      "error": match.group(3)}))
        elif logger.endswith("engine.memory_engine"):
            match = START.match(message)
            if match:
                result.append((when, "start", {"config": match.group(1), "error": match.group(2)}))
        elif logger.endswith("providers.codex_llm"):
            match = CODEX_QUOTA.match(message)
            if match:
                result.append((when, "start_quota", {"model": match.group(1), "error": match.group(2)}))
    return result


def start_role(install, settings, config, provider, model):
    """The role of one chain member named in a start line: the operation's own LLM ("primary" for the default
    one, else the operation) or a failover member of its chain."""
    own_provider, own_model = operation_llm(install, settings, config)
    if provider == own_provider and (own_model is None or model == own_model):  # no model set: the provider's default
        return "primary" if config == "default" else config
    return "failover member"


def operation_llm(install, settings, config):
    """(provider, model) of an operation's LLM as the install configures it; model None when not set here."""
    llm = read_env(install.llm_env_file)
    base = (settings.get("SYNEDARA_LLM_PROVIDER") or "", llm.get("HINDSIGHT_API_LLM_MODEL"))
    prefix = OPERATIONS.get(config)
    if prefix is None or config == "default":
        return base
    provider = llm.get(prefix + "PROVIDER")
    model = llm.get(prefix + "MODEL")
    return (provider or base[0], model or (None if provider else base[1]))


# --- the watch -------------------------------------------------------------------------------

def title_for(role, reason, kind):
    if reason == "startup":
        return f"the {role} LLM failed its start verification"
    moved = "; calls go to the failover members" if role == "primary" else ""
    if kind == "quota":
        return f"the {role} LLM has exhausted its quota or usage limit{moved}"
    return f"the {role} LLM keeps failing{moved}"


def hook_id(url):
    """Names the webhook a delivery result belongs to, without keeping the URL."""
    return hashlib.sha256(url.encode()).hexdigest()[:12] if url else None


class Watch:
    def __init__(self, install, runner, now):
        self.install, self.runner, self.now = install, runner, now
        self.settings = install.settings()
        self.redact = Redactor(install)
        self.state = load_or_reset(install)
        self.host = socket.gethostname()
        try:
            self.failures_needed = int(self.settings["SYNEDARA_ALERT_FAILURES"])
            self.window = timedelta(minutes=int(self.settings["SYNEDARA_ALERT_WINDOW_MINUTES"]))
            self.recheck = timedelta(minutes=int(self.settings["SYNEDARA_ALERT_RECHECK_MINUTES"]))
        except (KeyError, ValueError) as e:
            raise SynedaraError(f"the LLM watch settings are not valid ({e}): correct them on the Console's Advanced "
                                "settings page or with `synedara configure --set`")
        self.consecutive_cooldown = consecutive_cooldown(install, self.failures_needed)

    # alerts
    def message(self, text):
        outbox = self.state["outbox"]
        outbox.append({"time": iso(self.now), "text": text})
        if len(outbox) > OUTBOX_MAX:
            dropped = len(outbox) - OUTBOX_MAX
            del outbox[:dropped]
            count = (self.state.get("dropped") or {}).get("count", 0) + dropped
            self.state["dropped"] = {"time": iso(self.now), "count": count}
            warn(f"LLM watch: {dropped} older Slack message(s) dropped: more than {OUTBOX_MAX} were waiting")

    def open(self, key, when, provider, model, role, reason, error, kind=None):
        kind = kind or classify(error)
        member = f"{provider}/{model}" if model else f"the {key.split(':', 1)[-1]} LLM"
        title = title_for(role, reason, kind)
        error = self.redact(error)
        alert = self.state["alerts"].get(key)
        if alert:
            alert.update(last_seen=when, error=error)
            if alert["kind"] != kind or alert["reason"] != reason:
                alert.update(kind=kind, reason=reason, title=title, fix=fix(kind, provider))
            return
        alert = {"member": member, "provider": provider, "model": model, "role": role, "reason": reason,
                 "kind": kind, "title": title, "error": error, "fix": fix(kind, provider), "since": when,
                 "last_seen": when}
        self.state["alerts"][key] = alert
        info(f"{iso(self.now)} ALERT {member}: {title} ({KIND_LABELS[kind]}): {error}")
        self.message(f":rotating_light: Synedara on {self.host}: {member}: {title}.\nKind: {KIND_LABELS[kind]}.\n"
                     f"Error: {error}\nFix: {alert['fix']}")

    def close(self, key, why):
        alert = self.state["alerts"].pop(key, None)
        self.state["failures"].pop(key, None)
        if alert is None:
            return
        what = (f"the quota of {alert['member']} is back" if alert["kind"] == "quota"
                else f"{alert['member']} {why}")
        info(f"{iso(self.now)} RESOLVED {what}")
        self.message(f":white_check_mark: Synedara on {self.host}: resolved: {what}.")

    def key_with_role(self, role, provider):
        """The open alert of this role and provider, for a start failure whose model the install does not set."""
        return next((k for k, a in self.state["alerts"].items() if a["role"] == role and a["provider"] == provider),
                    None)

    def member_key(self, fields):
        """provider/model of a member line; a primary's alert opened by its start failure without a model set here
        (`config:default`) takes this key, so one LLM never has two alerts."""
        key = f"{fields['provider']}/{fields['model']}"
        alias = self.state["alerts"].get("config:default")
        if fields["idx"] == 0 and key not in self.state["alerts"] and alias and alias["provider"] == fields["provider"]:
            self.state["alerts"][key] = {**self.state["alerts"].pop("config:default"), "model": fields["model"],
                                         "member": key}
        return key

    # events
    def apply(self, when, event, fields, restart, pending):
        error = fields.get("error", "")
        after_start = restart is not None and parse_iso(when) >= restart["at"]
        if event == "start":
            member = START_MEMBER.match(fields["config"])
            if member:  # one member of a chain, named with its provider and model
                config, provider, model = member.groups()
                role = start_role(self.install, self.settings, config, provider, model)
                key = f"{provider}/{model}"
            else:
                config = fields["config"]
                provider, model = operation_llm(self.install, self.settings, config)
                role = "primary" if config == "default" else config
                key = f"{provider}/{model}" if model else (self.key_with_role(role, provider) or f"config:{config}")
            self.open(key, when, provider, model, role, "startup", error)
        elif event == "start_member":
            key = f"{fields['provider']}/{fields['model']}"
            self.open(key, when, fields["provider"], fields["model"], "failover member", "startup", error)
        elif event == "start_quota":
            key = f"openai-codex/{fields['model']}"
            self.open(key, when, "openai-codex", fields["model"], "Codex", "startup", error, kind="quota")
        elif event == "recovered":
            key = self.member_key(fields)
            pending.pop(key, None)
            self.close(key, "answers again")
            return
        elif event == "failed":
            key = self.member_key(fields)
            role = "primary" if fields["idx"] == 0 else "failover member"
            times = [t for t in self.state["failures"].get(key, [])
                     if parse_iso(t) > parse_iso(when) - self.window] + [when]
            self.state["failures"][key] = times
            if key in self.state["alerts"]:
                self.open(key, when, fields["provider"], fields["model"], role, "calls", error)
            else:  # decided once the whole read is applied: a recovery after it means no alert
                consecutive = bool(self.consecutive_cooldown and (fields.get("cooldown") or 0)
                                   >= self.consecutive_cooldown)
                pending[key] = (when, fields, role, error, consecutive or (pending.get(key) or (0,) * 5)[4])
        else:
            return
        if after_start:
            restart["confirmed"].add(key)

    def open_pending(self, pending):
        """A member opens an alert on a quota error, on SYNEDARA_ALERT_FAILURES failures within the window, or when
        upstream's own cooldown shows that many failures in a row (multi_llm.py:162-176)."""
        for key, (when, fields, role, error, consecutive) in pending.items():
            count = len([t for t in self.state["failures"].get(key, []) if parse_iso(t) > parse_iso(when) - self.window])
            if classify(error) == "quota" or count >= self.failures_needed or consecutive:
                self.open(key, when, fields["provider"], fields["model"], role, "calls", error)

    def inspect(self):
        """The engine container's state, or None when it does not exist. Any other failure is an error."""
        data = self.runner.run(["docker", "inspect", ENGINE], check=False, timeout=INSPECT_TIMEOUT)
        if data.returncode != 0:
            text = (data.stderr or data.stdout or "").strip()
            if "no such object" in text.lower() or "no such container" in text.lower():
                return None
            raise SynedaraError(f"docker inspect {ENGINE} failed: {self.redact(text)}")
        try:
            return (json.loads(data.stdout)[0] or {}).get("State") or {}
        except (ValueError, IndexError, TypeError, AttributeError) as e:
            raise SynedaraError(f"docker inspect {ENGINE} gave an unreadable result ({e})")

    def read(self):
        """Reads the log since the last run and applies it; True when the engine is up and judged (healthy, no
        restart pending), so the recheck may run."""
        container_state = self.inspect()
        if not container_state or container_state.get("Status") != "running":
            self.state["note"] = "the engine is not running; nothing read"
            return False
        started = container_state.get("StartedAt", "")
        healthy = (container_state.get("Health") or {}).get("Status", "healthy") == "healthy"
        if self.state.get("engine_started") is None:
            self.state["engine_started"] = started
        elif started != self.state["engine_started"]:
            pending = self.state.get("restart")
            if not pending or pending.get("started") != started:
                self.state["restart"] = {"started": started, "confirmed": []}
        since = self.state.get("last_log")
        since_arg = (docker_time(since)[0] if since else self.now - self.window).strftime("%Y-%m-%dT%H:%M:%SZ")
        result = self.runner.run(["docker", "logs", "--timestamps", "--since", since_arg, ENGINE], check=False,
                                 timeout=LOG_TIMEOUT)
        if result.returncode != 0:
            raise SynedaraError(f"docker logs {ENGINE} failed: "
                                + self.redact((result.stderr or result.stdout or "").strip()))
        found = records((result.stdout or "") + "\n" + (result.stderr or ""), after=since)
        if found:
            self.state["last_log"] = found[-1][0]
        restart = None
        if self.state.get("restart"):
            saved = self.state["restart"]
            at = docker_time(saved["started"])
            restart = {"at": at[0] if at else self.now, "confirmed": set(saved.get("confirmed", []))}
        pending = {}
        for when_text, event, fields in events(found):
            when = docker_time(when_text)
            self.apply(iso(when[0]) if when else iso(self.now), event, fields, restart, pending)
        self.open_pending(pending)
        if restart is not None:
            if healthy:  # the start verification ran before the engine served (guide Phase 8)
                self.judge_restart(restart)
                self.state["engine_started"] = self.state.pop("restart")["started"]
            else:
                self.state["restart"].update(confirmed=sorted(restart["confirmed"]))
        for key in list(self.state["failures"]):
            kept = [t for t in self.state["failures"][key] if parse_iso(t) > self.now - self.window]
            if kept:
                self.state["failures"][key] = kept
            else:
                del self.state["failures"][key]
        return healthy and not self.state.get("restart")

    def judge_restart(self, restart):
        """After the engine started again: an alert from before the start clears unless the new start confirmed
        it. Upstream verifies every member of every chain at start (memory_engine.py:1032-1074)."""
        for key, alert in list(self.state["alerts"].items()):
            if key in restart["confirmed"] or parse_iso(alert["last_seen"]) >= restart["at"]:
                continue
            self.close(key, "passed its start verification after the engine started again")

    def recheck_llms(self):
        """With an open alert: the per-LLM verification inside the engine (guide 6.4), at most every
        SYNEDARA_ALERT_RECHECK_MINUTES; a member that passes clears its alert."""
        last = self.state.get("last_recheck")
        if last and self.now - parse_iso(last) < self.recheck:
            return
        from .operations import verify_llms
        self.state["last_recheck"] = iso(self.now)
        rows = verify_llms(self.runner)
        for row in rows:
            key = f"{row['provider']}/{row['model']}"
            config = f"config:{row['slot'].replace('_', ' ')}" if row.get("position") == 0 else None
            for match in (key, config):
                if match not in self.state["alerts"]:
                    continue
                if row["status"] == "ok":
                    self.close(match, "passed its verification again")
                    continue
                alert = self.state["alerts"][match]
                kind = classify(row["error"])
                if row["status"] == "quota" and kind == "other":
                    kind = "quota"
                alert.update(error=self.redact(row["error"]), kind=kind, fix=fix(kind, alert["provider"]),
                             title=title_for(alert["role"], alert["reason"], kind))

    def deliver(self):
        url = self.install.secrets().get(WEBHOOK_KEY)
        outbox = self.state["outbox"]
        if not url:  # the banner says alerts reach only the Console and this log
            outbox.clear()
            self.state.pop("delivery", None)
            self.state.pop("dropped", None)
            return
        while outbox:
            try:
                post_json(url, {"text": outbox[0]["text"]}, SEND_TIMEOUT)
            except SynedaraError as e:
                error = self.redact(e)
                self.state["delivery"] = {"time": iso(self.now), "ok": False, "error": error, "hook": hook_id(url)}
                warn(f"LLM watch: Slack delivery failed ({len(outbox)} message(s) kept for the next run): {error}")
                return
            outbox.pop(0)
            self.state["delivery"] = {"time": iso(self.now), "ok": True, "error": None, "hook": hook_id(url)}
        self.state.pop("dropped", None)

    def run(self):
        self.state["last_run"] = iso(self.now)
        self.state.pop("note", None)
        code = 0
        try:
            if self.settings["SYNEDARA_AI"] != "on":
                for key in list(self.state["alerts"]):
                    self.close(key, "is not used: AI is off")
                self.state["note"] = "AI is off: there is no LLM to watch"
            elif self.read() and self.state["alerts"]:
                save(self.install, self.state)  # this run is on record while the recheck runs (up to minutes)
                self.recheck_llms()
            self.state["error"] = None
        except SynedaraError as e:
            self.state["error"] = self.redact(e)
            warn(f"LLM watch: {self.state['error']}")
            code = 1
        self.deliver()
        save(self.install, self.state)
        return code


def consecutive_cooldown(install, failures):
    """The cooldown upstream gives a member after `failures` failures in a row (base * 2**(n-1), multi_llm.py:162-176;
    base from HINDSIGHT_API_LLM_STRATEGY, default 60, config.py:2730), or None when it cannot tell (no cooldown,
    or the 3600 s cap reached earlier)."""
    try:
        strategy = json.loads(read_env(install.llm_env_file).get("HINDSIGHT_API_LLM_STRATEGY") or "{}")
        base = int(strategy.get("cooldown_seconds", 60)) if isinstance(strategy, dict) else 60
    except (ValueError, TypeError):
        base = 60
    needed = base * 2 ** (failures - 1)
    return needed if base > 0 and needed <= MAX_COOLDOWN_SECONDS else None


def load_or_reset(install):
    try:
        return load(install)
    except SynedaraError as e:
        warn(f"LLM watch: {e}; starting again from an empty state")
        return load_empty()


def load_empty():
    return {"alerts": {}, "failures": {}, "outbox": []}


def watch(install, runner, now=None):
    """One run of the watch; 0 when it ran, 1 when it could not read what it needs (recorded for the banner)."""
    if not install.exists():
        raise SynedaraError(f"no install at {install.runtime}")
    try:
        fd = os.open(install.runtime / "alerts.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise SynedaraError(f"cannot open {install.runtime / 'alerts.lock'}: {e}")
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # another watch is running; it covers this interval
        return Watch(install, runner, now or datetime.now(timezone.utc)).run()
    finally:
        os.close(fd)


# --- Slack ------------------------------------------------------------------------------------

def post_json(url, payload, timeout):
    """POST to a Slack incoming webhook. Errors never carry the URL (it is the credential)."""
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(200)
    except urllib.error.HTTPError as e:
        body = e.read(200).decode("utf-8", "replace").strip()
        raise SynedaraError(f"Slack answered HTTP {e.code}: {body}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SynedaraError(f"Slack not reached: {getattr(e, 'reason', None) or type(e).__name__}")


# --- what check, status and show report --------------------------------------------------------

def findings(install, settings, now=None):
    """[(level, message)] for `check`: an open alert fails (a quota warns), a failing last run or Slack delivery,
    and a scheduled watch that missed STALE_RUNS runs."""
    now = now or datetime.now(timezone.utc)
    try:
        state = load(install)
    except SynedaraError as e:
        return [("FAIL", f"LLM watch: {e}")]
    items = []
    for key, alert in sorted(state["alerts"].items()):
        level = "WARNING" if alert.get("kind") == "quota" else "FAIL"
        items.append((level, f"LLM {alert.get('role')} {alert.get('member')}: {KIND_LABELS.get(alert.get('kind'), '?')} "
                             f"since {alert.get('since')}: {alert.get('error')} ({alert.get('fix')})"))
    if state.get("error"):
        items.append(("FAIL", f"the LLM watch failed at its last run: {state['error']}"))
    for problem in delivery_problems(install, state):
        items.append(("WARNING", problem))
    if install.state().get("schedule") and not watch_running(install):
        last = state.get("last_run")
        remedy = "check this user's crontab, or turn the schedule off and on again on the Console's home page"
        if not last:
            items.append(("FAIL", f"the scheduled LLM watch has not run yet: {remedy}"))
        else:
            local = parse_iso(last).astimezone().replace(tzinfo=None)
            try:
                runs = cron.next_runs(settings["SYNEDARA_SCHEDULE_WATCH"], local, STALE_RUNS)
            except SynedaraError:
                runs = []
            if runs and now.astimezone().replace(tzinfo=None) > runs[-1]:
                items.append(("FAIL", f"the scheduled LLM watch has not run since {last}: {remedy}"))
    return items


def status_lines(install):
    try:
        state = load(install)
    except SynedaraError as e:
        return [f"LLM watch: {e}"]
    if not state.get("last_run"):
        return ["LLM watch: has not run yet"]
    open_alerts = state["alerts"]
    lines = [f"LLM watch: last run {state['last_run']}; "
             + (f"{len(open_alerts)} alert(s) open" if open_alerts else "no alert open")
             + (f" ({state['note']})" if state.get("note") else "")]
    for _, alert in sorted(open_alerts.items()):
        lines.append(f"  {alert.get('role')} {alert.get('member')}: {KIND_LABELS.get(alert.get('kind'), '?')} since "
                     f"{alert.get('since')}: {alert.get('error')}")
        lines.append(f"    fix: {alert.get('fix')}")
    if state.get("error"):
        lines.append(f"  last run failed: {state['error']}")
    lines += [f"  {problem}" for problem in delivery_problems(install, state)]
    return lines


def delivery_problems(install, state):
    """A failed Slack send to the webhook set now (one removed or replaced since does not count), and messages
    dropped while too many waited."""
    problems = []
    url = install.secrets().get(WEBHOOK_KEY)
    delivery = state.get("delivery") or {}
    if url and delivery and not delivery.get("ok") and delivery.get("hook") == hook_id(url):
        problems.append(f"LLM alerts are not reaching Slack (last try {delivery.get('time')}): {delivery.get('error')}; "
                        "the waiting messages are sent again at the next watch")
    dropped = state.get("dropped") or {}
    if url and dropped:
        problems.append(f"{dropped.get('count')} LLM alert message(s) were dropped before Slack took them "
                        f"(last at {dropped.get('time')}); see the watch log")
    return problems


def watch_running(install):
    """True while a watch holds its lock (a recheck can take minutes)."""
    try:
        fd = os.open(install.runtime / "alerts.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


# --- the command ------------------------------------------------------------------------------

def set_webhook(install, path):
    try:
        mode = os.stat(path).st_mode
        text = open(path, encoding="utf-8").read().strip()
    except (OSError, UnicodeDecodeError) as e:
        raise SynedaraError(f"--webhook-file {path}: {e}")
    if mode & 0o077:
        raise SynedaraError(f"--webhook-file {path} must be mode 0600 or stricter (it holds a credential)")
    check_webhook(text)
    install.save_secrets({**install.secrets(), WEBHOOK_KEY: text})
    info("Slack webhook set: opened and cleared LLM alerts are sent there from the next watch.")


def cmd_alerts(install, runner, args):
    if args.action != "slack" and (args.webhook_file or args.clear):
        raise SynedaraError("--webhook-file and --clear belong to `alerts slack`", code=2)
    if args.action == "watch":
        return watch(install, runner)
    if not install.exists():
        raise SynedaraError(f"no install at {install.runtime}")
    if args.action == "show":
        for text in status_lines(install):
            info(text)
        info(f"Slack webhook: {'set' if install.secrets().get(WEBHOOK_KEY) else 'not set'}")
        return 0
    if args.action == "test":
        url = install.secrets().get(WEBHOOK_KEY)
        if not url:
            raise SynedaraError("no Slack webhook is set: set it on the Console's home page or with "
                                "`synedara alerts slack --webhook-file FILE`")
        post_json(url, {"text": f"Synedara on {socket.gethostname()}: a test message from the LLM watch. LLM alerts "
                                "reach this channel."}, SEND_TIMEOUT)
        info("Test message sent to Slack.")
        return 0
    if bool(args.webhook_file) == bool(args.clear):
        raise SynedaraError("`alerts slack` takes --webhook-file FILE or --clear", code=2)
    if args.clear:
        secrets = install.secrets()
        secrets.pop(WEBHOOK_KEY, None)
        install.save_secrets(secrets)
        info("Slack webhook removed: LLM alerts reach only the Console and the watch log.")
        return 0
    set_webhook(install, args.webhook_file)
    return 0
