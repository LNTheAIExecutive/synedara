"""ops/snapshot.py against a stub of the Hindsight REST shapes it reads (v1.0.0 and later).

The stub answers like v1.0.0 and v1.1.0: the retired profile endpoint returns 410, the
knowledge-page listing omits source_query/max_tokens/trigger unless
detail=content is requested, and the directives listing hides inactive
directives unless active_only=false is requested.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SNAPSHOT = Path(__file__).resolve().parents[1] / "snapshot.py"
TOKEN = "test-token"
BANK = "test-bank"


def make_state():
    return {
        "page_trigger": {"refresh_cron": "0 3 * * *"},
        "directives": [
            {"id": "d-active", "name": "a", "is_active": True},
            {"id": "d-inactive", "name": "b", "is_active": False},
        ],
    }


class StubHandler(BaseHTTPRequestHandler):
    state = make_state()
    seen_paths = []

    def log_message(self, *args):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        type(self).seen_paths.append(url.path)
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._send(401, {"detail": "Invalid API key"})
        prefix = f"/v1/default/banks/{BANK}"
        if url.path == "/v1/default/banks":
            return self._send(200, {"banks": [{"bank_id": BANK}], "total": 1})
        if url.path == f"{prefix}/profile":
            return self._send(410, {"detail": "removed"})
        if url.path == f"{prefix}/mental-models":
            page = {"id": "p1", "name": "page", "tags": [], "created_at": "2026-10-01T00:00:00+00:00"}
            if query.get("detail", ["metadata"])[0] != "metadata":
                page.update(source_query="q", max_tokens=512, trigger=self.state["page_trigger"])
            return self._send(200, {"items": [page], "total": 1, "limit": 100, "offset": 0})
        if url.path == f"{prefix}/directives":
            items = self.state["directives"]
            if query.get("active_only", ["true"])[0] != "false":
                items = [d for d in items if d["is_active"]]
            return self._send(200, {"items": items, "total": len(items), "limit": 100, "offset": 0})
        if url.path == f"{prefix}/stats":
            return self._send(200, {"total_nodes": 3, "total_documents": 1, "total_observations": 0,
                                    "total_links": 2, "pending_operations": 0, "failed_operations": 0})
        if url.path == f"{prefix}/tags":
            return self._send(200, {"items": [{"tag": "t", "count": 3}], "total": 1})
        if url.path == f"{prefix}/config":
            return self._send(200, {"bank_id": BANK, "config": {"reflect_mission": "m"}})
        if url.path == f"{prefix}/webhooks":
            return self._send(200, {"items": []})
        if url.path == f"{prefix}/knowledge-base/tree":
            return self._send(200, {"roots": [{"id": "p1", "timestamp": "x", "children": []}]})
        return self._send(404, {"detail": "not found"})


class SnapshotAgainstV1Test(unittest.TestCase):
    def setUp(self):
        StubHandler.state = make_state()
        StubHandler.seen_paths = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.secrets = Path(self.tmp.name, "secrets.env")
        self.secrets.write_text(f"HINDSIGHT_API_TENANT_API_KEY={TOKEN}\n")
        os.chmod(self.secrets, 0o600)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def run_snapshot(self, *args):
        env = dict(os.environ, HINDSIGHT_API_URL=f"http://127.0.0.1:{self.server.server_port}",
                   HINDSIGHT_SECRETS_FILE=str(self.secrets), NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
        return subprocess.run([sys.executable, "-I", str(SNAPSHOT), *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def take(self, name):
        out = Path(self.tmp.name, name)
        result = self.run_snapshot("take", str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        return out

    def test_take_does_not_read_retired_profile(self):
        self.take("a.json")
        self.assertNotIn(f"/v1/default/banks/{BANK}/profile", StubHandler.seen_paths)

    def test_take_records_page_settings_and_inactive_directives(self):
        data = json.loads(self.take("a.json").read_text())
        settings = data["settings"][BANK]
        self.assertEqual(settings["pages"][0]["trigger"], {"refresh_cron": "0 3 * * *"})
        self.assertEqual(settings["pages"][0]["source_query"], "q")
        self.assertEqual(settings["pages"][0]["max_tokens"], 512)
        self.assertEqual([d["id"] for d in settings["directives"]], ["d-active", "d-inactive"])

    def test_compare_identical(self):
        a, b = self.take("a.json"), self.take("b.json")
        result = self.run_snapshot("compare", str(a), str(b))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("IDENTICAL", result.stdout)

    def test_compare_detects_page_trigger_change(self):
        a = self.take("a.json")
        StubHandler.state["page_trigger"] = {"refresh_after_consolidation": True}
        b = self.take("b.json")
        result = self.run_snapshot("compare", str(a), str(b))
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{BANK}: settings.pages differs", result.stdout)

    def test_compare_detects_inactive_directive_change(self):
        a = self.take("a.json")
        StubHandler.state["directives"][1]["name"] = "changed"
        b = self.take("b.json")
        result = self.run_snapshot("compare", str(a), str(b))
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{BANK}: settings.directives differs", result.stdout)

    def test_take_fails_visibly_on_http_error(self):
        self.secrets.write_text("HINDSIGHT_API_TENANT_API_KEY=wrong\n")
        result = self.run_snapshot("take", str(Path(self.tmp.name, "x.json")))
        self.assertEqual(result.returncode, 2)
        self.assertIn("HTTP 401", result.stderr)


if __name__ == "__main__":
    unittest.main()
