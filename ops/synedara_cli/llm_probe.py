"""Runs INSIDE the engine container (piped to `python3 -I -`): verifies every configured LLM on its own.

Upstream's engine start only warns for an LLM that fails its check, member by member and within 10 s
(engine/memory_engine.py:1032-1074 at v1.3.0), so a withdrawn primary model hides behind a working member. This
probe builds the LLM configuration through upstream's own path, MemoryEngine's constructor, which resolves
the default chain and the retain, reflect, consolidation and mental-model refresh chains exactly as the server
does (engine/memory_engine.py:3231-3512 at v1.3.0). It then calls each distinct provider's own verify_connection()
(e.g. engine/providers/codex_llm.py:572). Nothing is patched; nothing is written.

Output: one line per LLM, `SYNEDARA-PROBE {json}`, with status ok | quota | failed. Credentials never appear:
configured key values, and the value of every credential-named variable in the engine's environment, are
replaced in every error text and log line. A separately configured vision LLM (HINDSIGHT_API_VLM_*, memory_engine.py:3287-3347) is verified too.
"""
import asyncio
import json
import logging
import os
import re
import sys

PREFIX = "SYNEDARA-PROBE "
TIMEOUT_SECONDS = 90
SLOTS = (("default", "_llm_config"), ("retain", "_retain_llm_config"), ("reflect", "_reflect_llm_config"),
         ("consolidation", "_consolidation_llm_config"), ("mental_model_refresh", "_mental_model_refresh_llm_config"),
         ("vision", "_vlm_config"))
QUOTA = re.compile(r"\b429\b|usage_limit|quota|rate.?limit", re.IGNORECASE)
# The CLI's credential-name rule (synedara_cli/settings.py SECRET_NAME); this file runs alone in the engine.
SECRET_NAME = re.compile(r"(_KEY$|_KEY_|_TOKEN$|SECRET|PASSWORD|(?<!_DEBUG)_HEADERS|CREDENTIALS|DATABASE_URL$"
                         r"|LITELLMROUTER_CONFIG$)")


def env_secrets(environ):
    return [v for k, v in environ.items() if SECRET_NAME.search(k) and v]


class RedactLogs(logging.Filter):
    """Providers log their errors (Codex logs a quota error in full); those lines reach the CLI's error text."""

    def __init__(self, secrets):
        super().__init__()
        self.secrets = secrets

    def filter(self, record):
        message = record.getMessage()
        for secret in self.secrets:
            if secret and len(secret) >= 6:
                message = message.replace(secret, "<redacted>")
        record.msg, record.args = message, None
        return True


def classify(error_text):
    """Quota exhaustion is a warning, as upstream treats it at startup (codex_llm.py:563-566)."""
    return "quota" if QUOTA.search(error_text or "") else "failed"


class QuotaLog(logging.Handler):
    """Codex's verify_connection logs quota exhaustion and returns instead of raising."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.seen = False

    def emit(self, record):
        if "quota exhausted" in record.getMessage().lower():
            self.seen = True


def redact(text, secrets):
    for secret in secrets:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "<redacted>")
    return text[:400]


def emit(**fields):
    print(PREFIX + json.dumps(fields, sort_keys=True), flush=True)


async def verify(llm, secrets):
    handler = QuotaLog()
    logging.getLogger().addHandler(handler)
    try:
        await asyncio.wait_for(llm.verify_connection(), timeout=TIMEOUT_SECONDS)
        return ("quota", "quota exhausted (reported by the provider)") if handler.seen else ("ok", "")
    except Exception as e:  # noqa: BLE001 - every failure is reported, none is fatal here
        text = redact(f"{type(e).__name__}: {e}", secrets)
        return classify(text), text
    finally:
        logging.getLogger().removeHandler(handler)


async def main():
    environment = env_secrets(os.environ)
    try:
        from hindsight_api.engine.memory_engine import MemoryEngine
        from hindsight_api.engine.multi_llm import MultiLLMProvider
        engine = MemoryEngine()
    except Exception as e:  # noqa: BLE001
        emit(slot="default", position=0, role="primary", provider="?", model="?", status="failed",
             error=redact(f"cannot build the engine's LLM configuration: {type(e).__name__}: {e}", environment))
        return
    seen = {}
    for slot, attribute in SLOTS:
        chain = getattr(engine, attribute)
        members = chain.members if isinstance(chain, MultiLLMProvider) else [chain]
        for position, llm in enumerate(members):
            role = "primary" if position == 0 else f"member {position}"
            key = (llm.provider, llm.model, getattr(llm, "base_url", None), getattr(llm, "api_key", None),
                   getattr(llm, "codex_home", None) or getattr(llm, "_codex_home", None))
            if llm.provider == "none":
                continue
            if key not in seen:
                seen[key] = await verify(llm, [getattr(llm, "api_key", None) or "", *environment])
                status, error = seen[key]
                emit(slot=slot, position=position, role=role, provider=llm.provider, model=llm.model,
                     status=status, error=error)
    await engine_cleanup(engine)


async def engine_cleanup(engine):
    """Close the providers' clients; a failure is reported on stderr and does not change the result."""
    for slot, attribute in SLOTS:
        try:
            await getattr(engine, attribute).cleanup()
        except Exception as e:  # noqa: BLE001
            print(f"cleanup of the {slot} LLM failed: {type(e).__name__}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    for log_handler in logging.getLogger().handlers:
        log_handler.addFilter(RedactLogs(env_secrets(os.environ)))
    asyncio.run(main())
