"""Test doubles for the synedara CLI: a recording command runner and a stub engine API."""
import json
import re
import subprocess
import tempfile
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from synedara_cli.util import Runner, SynedaraError

TOKEN = "test-tenant-key"
REPO = Path(__file__).resolve().parents[2]
PLUGIN_VERSION = (REPO / "plugin" / "public" / "plugin-version").read_text().strip()
# BankTemplateManifest.model_json_schema() of the pinned release (what /v1/bank-template-schema
# serves); test_banks checks it against hindsight_api when that is importable.
TEMPLATE_SCHEMA = json.loads((REPO / "ops" / "tests" / "fixtures" / "bank-template-schema-v1.3.0.json").read_text())
EXTRACTION_MODES = ("concise", "verbose", "custom", "verbatim", "chunks")


def result(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class FakeRunner(Runner):
    """Records every command. `rules` are (predicate, response) pairs tried in order; a
    response is a CompletedProcess or a callable(args, kwargs) returning one. `docker compose
    config` runs the real CLI (no daemon needed) unless a rule answers it first."""

    def __init__(self, rules=None):
        self.calls = []
        self.rules = list(rules or [])
        self.real = Runner()

    def on(self, predicate, response):
        self.rules.insert(0, (predicate, response))

    def run(self, args, *, check=True, **kwargs):
        args = [str(a) for a in args]
        self.calls.append(types.SimpleNamespace(args=args, kwargs=kwargs))
        for predicate, response in self.rules:
            if predicate(args):
                out = response(args, kwargs) if callable(response) else response
                break
        else:
            if args[:2] == ["docker", "compose"] and "config" in args:
                return self.real.run(args, check=check, **kwargs)
            out = result()
        if check and out.returncode != 0:
            raise SynedaraError(f"{' '.join(args[:6])} failed (exit {out.returncode}): {out.stderr}")
        return out

    def commands(self, *prefix):
        return [c.args for c in self.calls if c.args[:len(prefix)] == list(prefix)]

    def compose_actions(self):
        """The compose subcommand and its arguments, for every compose call except config."""
        actions = []
        for c in self.commands("docker", "compose"):
            for i, a in enumerate(c):
                if a in ("pull", "up", "stop", "start", "down", "rm", "ps", "restart"):
                    actions.append(c[i:])
                    break
        return actions


def has(*words):
    return lambda args: all(w in args for w in words)


def contains(text):
    return lambda args: any(text in a for a in args)


def starts(*prefix):
    return lambda args: args[:len(prefix)] == list(prefix)


def healthy_inspect(image="img", labels=None, status="healthy"):
    return result(stdout=json.dumps([{"Image": "sha256:local", "State": {"Status": "running", "Health": {"Status": status}},
                                      "Config": {"Image": image, "Labels": labels or {}}}]))


class StubEngine:
    """The pinned Hindsight release's REST shapes the CLI uses, in memory."""

    def __init__(self):
        self.banks = {}           # id -> {"config": {...}, "extra": {...}}; "mission" from a PUT
        self.models = {}          # id -> {mental model id: manifest item}
        self.directives = {}      # id -> {name: manifest item}
        self.webhooks = {}        # id -> [webhook]
        self.allowed = None       # set of bank ids: the allowlist validator, when set
        self.instructions = {}    # file name -> text, as the gateway serves /synedara/i/<key>.md
        self.instructions_status = None  # an HTTP status the gateway answers instead, e.g. 500
        self.items = {}           # bank -> {document_id: the retained item}
        self.fail_documents = set()
        self.fail_after_store = set()  # stored, then answered 500, as a timeout after the engine stored it
        self.empty_delete_answer = False  # True: a document DELETE answers 204 without a body
        self.garbled_documents = set()  # answered 200 with a body that is not JSON
        self.truncated_documents = set()  # answered 200, then the connection closes before the body ends
        self.stored_text = lambda text: text  # None: the bank keeps no document text
        # With AI on the engine stores what its LLM extracts, not the text: content -> list of facts (None:
        # verbatim). Recall then searches those facts by shared words, as a semantic search would.
        self.extract = None
        self.facts = {}
        self.docs = {}
        self.pages = {}
        self.requests = []
        self.stats = {}
        self.plugin_version = PLUGIN_VERSION
        self.down = False         # True: every request answers 503, as a stopped engine behind the gateway
        self.fail_deletes = set()  # (kind, id) pairs whose DELETE answers 500
        engine = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, status, body=None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n)) if n else None

            def handle_any(self, method):
                url = urlparse(self.path)
                body = self.body() if method in ("PUT", "POST", "PATCH") else None
                engine.requests.append((method, url.path, url.query, body))
                if engine.down:
                    return self.send(503, {"detail": "no upstream"})
                if url.path == "/health":
                    return self.send(200, {"status": "healthy"})
                if url.path == "/version":
                    return self.send(200, {"api_version": "1.0.0"})
                if url.path == "/v1/bank-template-schema" and method == "GET":
                    return self.send(200, TEMPLATE_SCHEMA)
                if url.path.startswith("/synedara/i/") and engine.instructions_status:
                    return self.send(engine.instructions_status, {"detail": "error"})
                if url.path.startswith("/synedara/i/"):
                    text = engine.instructions.get(url.path.rsplit("/", 1)[-1])
                    if text is None:
                        return self.send(404, {"detail": "not found"})
                    data = text.encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    return self.wfile.write(data)
                if url.path == "/synedara/plugin-version":
                    data = f"{engine.plugin_version}\n".encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    return self.wfile.write(data)
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self.send(401, {"detail": "Invalid API key"})
                parts = [unquote(p) for p in url.path.split("/") if p]
                if parts[:3] != ["v1", "default", "banks"]:
                    return self.send(404, {"detail": "not found"})
                rest = parts[3:]
                if not rest and method == "GET":
                    # a new bank's name is its id; q filters on id or name, case-insensitive (api/http.py:5993)
                    q = (parse_qs(url.query).get("q") or [""])[0].lower()
                    banks = [{"bank_id": b, "name": meta.get("name", b), **meta.get("extra", {})}
                             for b, meta in sorted(engine.banks.items())
                             if q in b.lower() or q in meta.get("name", b).lower()]
                    return self.send(200, {"banks": banks, "total": len(banks)})
                bank = rest[0]
                if len(rest) == 1 and method == "PATCH":  # update_bank: an existing bank only (api/http.py:8317)
                    if bank not in engine.banks:
                        return self.send(404, {"detail": f"Bank '{bank}' not found"})
                    if body.get("name") is not None:
                        engine.banks[bank]["name"] = body["name"]
                    return self.send(200, {"bank_id": bank, "name": engine.banks[bank].get("name", bank)})
                if len(rest) == 1 and method == "PUT":
                    engine.banks.setdefault(bank, {})["mission"] = body.get("reflect_mission")
                    return self.send(200, {"bank_id": bank})
                if rest[1:] == ["import"] and method == "POST":
                    return self.send(*engine.import_template(bank, body, "dry_run=true" in url.query))
                if rest[1:] == ["config"] and method == "DELETE" and bank in engine.banks:
                    engine.banks[bank]["config"] = {}  # every override; the mission set by PUT is not one
                    return self.send(200, {"bank_id": bank, "config": {}, "overrides": {}})
                if rest[1:] == ["export"] and method == "GET":
                    if bank not in engine.banks:
                        return self.send(404, {"detail": f"Bank '{bank}' not found"})
                    return self.send(200, engine.export_template(bank))
                if rest[1:] == ["webhooks"] and bank in engine.banks:
                    hooks = engine.webhooks.setdefault(bank, [])
                    if method == "GET":
                        return self.send(200, {"items": [{k: v for k, v in h.items() if k != "secret"}
                                                         for h in hooks], "total": len(hooks)})
                    if engine.allowed is not None and bank not in engine.allowed:
                        return self.send(403, {"detail": "not in the configured banks"})
                    hook = {"id": f"00000000-0000-0000-0000-{len(hooks) + 1:012d}", "bank_id": bank,
                            "url": body["url"], "event_types": body.get("event_types", ["consolidation.completed"]),
                            "enabled": body.get("enabled", True), "secret": body.get("secret"),
                            "http_config": body.get("http_config", {"method": "POST", "timeout_seconds": 30,
                                                                    "headers": {}, "params": {}})}
                    hooks.append(hook)
                    return self.send(201, {k: v for k, v in hook.items() if k != "secret"})
                if rest[1:2] == ["webhooks"] and method == "DELETE":
                    if ("webhook", rest[2]) in engine.fail_deletes:
                        return self.send(500, {"detail": "delete failed"})
                    hooks = engine.webhooks.get(bank, [])
                    kept = [h for h in hooks if h["id"] != rest[2]]
                    if len(kept) == len(hooks):
                        return self.send(404, {"detail": "no webhook"})
                    engine.webhooks[bank] = kept
                    return self.send(200, {"success": True})
                if rest[1:2] == ["webhooks"] and method == "PATCH":
                    for hook in engine.webhooks.get(bank, []):
                        if hook["id"] == rest[2]:
                            hook.update(body)
                            return self.send(200, {k: v for k, v in hook.items() if k != "secret"})
                    return self.send(404, {"detail": "no webhook"})
                if bank not in engine.banks:
                    return self.send(404, {"detail": f"bank {bank} not found"})
                if len(rest) == 1 and method == "DELETE":
                    engine.banks.pop(bank)
                    return self.send(200, {"success": True})
                if rest[1:] == ["memories"] and method == "POST":
                    for item in body["items"]:
                        if item.get("document_id") in engine.truncated_documents:
                            self.send_response(200)
                            self.send_header("Content-Length", "1000")
                            self.end_headers()
                            self.wfile.write(b'{"success": tr')
                            self.close_connection = True
                            return None
                        if item.get("document_id") in engine.garbled_documents:
                            data = b"<html>proxy page</html>"
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(data)))
                            self.end_headers()
                            return self.wfile.write(data)
                        if item.get("document_id") in engine.fail_documents:
                            return self.send(500, {"detail": "extraction failed"})
                        engine.docs.setdefault(bank, {})[item.get("document_id")] = item["content"]
                        if engine.extract is not None:
                            engine.facts.setdefault(bank, {})[item.get("document_id")] = engine.extract(item["content"])
                        engine.items.setdefault(bank, {})[item.get("document_id")] = item
                        if item.get("document_id") in engine.fail_after_store:
                            return self.send(500, {"detail": "request timed out"})
                    return self.send(200, {"success": True})
                if rest[1:2] == ["documents"] and method == "GET":
                    text = engine.docs.get(bank, {}).get(rest[2])
                    if text is None:
                        return self.send(404, {"detail": "Document not found"})
                    stored = engine.stored_text(text) if engine.stored_text else None
                    return self.send(200, {"id": rest[2], "bank_id": bank, "original_text": stored})
                if rest[1:] == ["memories", "recall"]:
                    q = body["query"]
                    if engine.extract is not None:
                        words = {w.lower().strip('.') for w in q.split() if len(w) >= 6}
                        hits = [{"text": f} for facts in engine.facts.get(bank, {}).values() for f in facts
                                if words & {w.lower().strip('.') for w in f.split()}]
                        return self.send(200, {"results": hits})
                    hits = [{"text": t} for t in engine.docs.get(bank, {}).values() if q in t]
                    return self.send(200, {"results": hits})
                if rest[1:2] == ["documents"] and method == "DELETE":
                    if ("document", rest[2]) in engine.fail_deletes:
                        return self.send(500, {"detail": "delete failed"})
                    if rest[2] not in engine.docs.get(bank, {}):
                        return self.send(404, {"detail": "Document not found"})  # http.py:8451
                    engine.docs.get(bank, {}).pop(rest[2], None)
                    engine.facts.get(bank, {}).pop(rest[2], None)
                    return self.send(204) if engine.empty_delete_answer else self.send(200, {"success": True})
                if rest[1:] == ["reflect"]:
                    return self.send(200, {"text": "ready"})
                if rest[1:] == ["stats"]:
                    return self.send(200, engine.stats.get(bank, {"failed_operations": 0, "pending_operations": 0}))
                if rest[1:] == ["mental-models"] and method == "GET":
                    detail = parse_qs(url.query).get("detail", ["metadata"])[0]
                    items = []
                    for page in engine.pages.get(bank, []):
                        item = {"id": page["id"], "name": page["name"]}
                        if detail != "metadata":
                            item["trigger"] = page["trigger"]
                        items.append(item)
                    return self.send(200, {"items": items, "total": len(items)})
                if rest[1:2] == ["mental-models"] and method == "DELETE":
                    if ("mental_model", rest[2]) in engine.fail_deletes:
                        return self.send(500, {"detail": "delete failed"})
                    if engine.models.get(bank, {}).pop(rest[2], None) is None:
                        return self.send(404, {"detail": "Mental model not found"})
                    return self.send(200, {"status": "deleted"})
                if rest[1:] == ["directives"] and method == "GET":
                    items = [{"id": f"directive-{name}", "bank_id": bank, **item}
                             for name, item in engine.directives.get(bank, {}).items()]
                    return self.send(200, {"items": items, "total": len(items), "limit": 1000, "offset": 0})
                if rest[1:2] == ["directives"] and method == "DELETE":
                    if ("directive", rest[2]) in engine.fail_deletes:
                        return self.send(500, {"detail": "delete failed"})
                    name = rest[2].removeprefix("directive-")
                    if engine.directives.get(bank, {}).pop(name, None) is None:
                        return self.send(404, {"detail": "Directive not found"})
                    return self.send(200, {"status": "deleted"})
                if rest[1:2] == ["mental-models"] and method == "PATCH":
                    for page in engine.pages.get(bank, []):
                        if page["id"] == rest[2]:
                            page["trigger"] = body["trigger"]
                            return self.send(200, page)
                    return self.send(404, {"detail": "no page"})
                return self.send(404, {"detail": "not found"})

            def do_GET(self):
                self.handle_any("GET")

            def do_PUT(self):
                self.handle_any("PUT")

            def do_POST(self):
                self.handle_any("POST")

            def do_PATCH(self):
                self.handle_any("PATCH")

            def do_DELETE(self):
                self.handle_any("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    # --- bank template manifest, as api/http.py:4194-4660 of the pinned release ------------
    def import_template(self, bank, body, dry_run):
        if not isinstance(body, dict) or body.get("version") != "1":
            return 400, {"detail": "Template schema validation failed: version: Field required"}
        config = body.get("bank") or {}
        mode = config.get("retain_extraction_mode")
        if mode is not None and mode not in EXTRACTION_MODES:
            return 400, {"detail": f"Template validation failed: bank.retain_extraction_mode: must be one of "
                                   f"{EXTRACTION_MODES}, got '{mode}'"}
        if dry_run:
            return 200, {"bank_id": bank, "dry_run": True}
        if self.allowed is not None and bank not in self.allowed:
            return 403, {"detail": f"bank '{bank}' is not in the configured banks; create refused"}
        entry = self.banks.setdefault(bank, {})
        entry.setdefault("config", {}).update(config)
        for item in body.get("mental_models") or []:
            self.models.setdefault(bank, {})[item["id"]] = item
        for item in body.get("directives") or []:
            self.directives.setdefault(bank, {})[item["name"]] = item
        return 200, {"bank_id": bank, "config_applied": bool(config)}

    def export_template(self, bank):
        config = dict(self.banks[bank].get("config") or {})
        if self.banks[bank].get("mission") and "reflect_mission" not in config:
            config["reflect_mission"] = self.banks[bank]["mission"]
        models = list(self.models.get(bank, {}).values())
        directives = list(self.directives.get(bank, {}).values())
        return {"version": "1", "bank": config or None, "mental_models": models or None,
                "directives": directives or None}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def no_console(testcase):
    """An install in a unit test records the Synedara Console's start (guide 7.0) instead of running one."""
    from unittest import mock
    patched = {}
    for name in ("enable", "start"):
        patcher = mock.patch(f"synedara_console.service.{name}")
        patched[name] = patcher.start()
        testcase.addCleanup(patcher.stop)
    return patched


def runtime_dir():
    return tempfile.TemporaryDirectory(prefix="synedara-test-")


def write_settings(runtime, settings, banks, secrets=None):
    from synedara_cli.util import write_env
    runtime = Path(runtime)
    write_env(runtime / "settings.env", settings)
    (runtime / "banks.json").write_text(json.dumps(banks))
    write_env(runtime / "secrets.env", secrets or {
        "SYNEDARA_TENANT_API_KEY": TOKEN, "SYNEDARA_MCP_TOKEN": "test-mcp-token",
        "SYNEDARA_ADMIN_UI_KEY": "test-ui-key"})


def secrets_in(text, secrets):
    return [k for k, v in secrets.items() if v and len(v) > 6 and re.search(re.escape(v), text)]
