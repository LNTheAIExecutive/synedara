"""Agent instructions (guide 6.7): the operator's text plus a bank table from the banks file.

Coding agents get it through the plugin's own `toolGuideExtra` (hindsight-integrations/coding-agents/
src/core/config.ts:150-154 at 0.8.8): text added after the built-in tool guide, never replacing it. The
client fetches it from the gateway at `/synedara/i/<key>.md`, where <key> is derived from the tenant key: a
machine holding the credentials can find it, nobody else on the LAN can, and the gateway holds no secret.
Web assistants get the same text with `synedara instructions --web`, pasted by the operator.
"""
import hashlib
from pathlib import Path

from .util import SynedaraError, write_text_atomic

MAX_BYTES = 32 * 1024


def path_key(token):
    """The file name a client with this tenant key fetches (the same function is in synedara-client)."""
    return hashlib.sha256(f"synedara-instructions:{token}".encode()).hexdigest()[:40]


def check_text(data, where="--instructions"):
    """The operator's instructions as bytes: at most MAX_BYTES of UTF-8 text; returns the text."""
    if len(data) > MAX_BYTES:
        raise SynedaraError(f"{where}: {len(data)} bytes; at most {MAX_BYTES} (it is sent with every "
                            "agent session)")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise SynedaraError(f"{where}: not UTF-8 text")


def read_operator_file(path, option="--instructions"):
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as e:
        raise SynedaraError(f"{option} {path}: {e}")
    return check_text(data, f"{option} {path}").strip()


def purpose(bank):
    """`purpose`, else the first line of the reflect mission (guide 6.7)."""
    if bank.get("purpose"):
        return bank["purpose"].strip()
    mission = bank.get("mission") or ((bank.get("template") or {}).get("bank") or {}).get("reflect_mission") or ""
    first = next((line.strip() for line in mission.splitlines() if line.strip()), "")
    return first or "(no purpose given)"


def bank_table(banks):
    rows = ["| bank | what belongs in it |", "|---|---|"]
    rows += [f"| `{b['id']}` | {purpose(b).replace('|', '/')} |" for b in banks]
    return "\n".join(rows)


def compose(install, settings, web=False, operator_text=None):
    """The full text: operator instructions (the saved ones, or `operator_text` for a preview), then the bank
    table (and, for web assistants, the default bank)."""
    parts = []
    if operator_text is None and install.instructions_file.exists():
        operator_text = install.instructions_file.read_text()
    if (operator_text or "").strip():
        parts.append(operator_text.strip())
    banks = install.banks()
    parts.append("## Memory banks\n\nOnly these banks exist; write each memory to the bank it belongs to.\n\n"
                 + bank_table(banks))
    if web:
        # Only agentgateway (access=online) injects the default bank; at local nothing does.
        default = settings.get("SYNEDARA_MCP_DEFAULT_BANK") if settings.get("SYNEDARA_ACCESS") == "online" else None
        parts.append(f"With the memory tools, the default bank is `{default}`; name another bank with the tool's "
                     "bank_id." if default else
                     "There is no default bank: name the bank with the tool's bank_id in every call.")
    return "\n\n".join(parts) + "\n"


def render(install, settings, secrets):
    """<runtime>/rendered/client/<key>.md for the gateway; files for older keys are removed."""
    directory = install.rendered / "client"
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{path_key(secrets['SYNEDARA_TENANT_API_KEY'])}.md"
    for old in directory.glob("*.md"):
        if old.name != name:
            old.unlink()
    write_text_atomic(directory / name, compose(install, settings), 0o600)
