"""The bank data and documents page (guide Phase 7.6): export, import, repair, configuration export, document
uploads, and downloads of what a job wrote."""
import json
import os
import re
import stat
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

from synedara_cli.util import read_env, write_env
from synedara_console import bank_data_page, server, uploads

from .support import StubEngine
from .test_console import ConsoleHarness
from .test_uploads import BOUNDARY, body

ZIP = b"PK\x03\x04" + b"\x00" * 60


class BankDataPageTest(ConsoleHarness):
    def setUp(self):
        super().setUp()
        self.engine = StubEngine()
        self.addCleanup(self.engine.close)
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_LAN_PORT": str(self.engine.port),
                                                  "SYNEDARA_LAN_URL": "http://memory.synedara.test:8750"})
        for bank in ("test-a", "test-b"):
            self.engine.banks[bank] = {"config": {}}
        self.engine.stats["test-a"] = {"total_documents": 3, "total_nodes": 40}
        self.started = []
        patcher = mock.patch.object(bank_data_page.jobs, "start", side_effect=self.record)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_up_account()

    def record(self, install, request, user, cleanup=()):
        self.started.append({"request": request, "cleanup": [str(c) for c in cleanup]})
        return f"{len(self.started):032x}"

    def post(self, path, fields):
        status, _, html = self.request("/banks/data/test-b")
        return self.request(path, {"csrf": self.csrf(html), **fields})

    def upload(self, path, parts, csrf=True, headers=None):
        if csrf:
            status, _, html = self.request("/banks/data/test-b")
            parts = [("csrf", self.csrf(html))] + list(parts)
        data = body(parts)
        req = urllib.request.Request(f"{self.scheme}://127.0.0.1:{self.port}{path}", data=data, headers={
            "Content-Type": f"multipart/form-data; boundary={BOUNDARY}", **(headers or {})})
        try:
            with self.opener.open(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, dict(e.headers), e.read().decode()

    def uploads_left(self):
        return sorted(p.name for p in (self.runtime / "console").glob("uploads-*"))

    def test_the_page(self):
        status, _, html = self.request("/banks/data/test-a")
        self.assertEqual(status, 200)
        for text in ("Export data", "Import an archive", "Repair", "Export configuration", "Documents",
                     'href="http://memory.synedara.test:8750/banks/test-a?view=documents"', "3 documents"):
            self.assertIn(text, html)
        self.assertIn("holds data", html)  # the import is refused for a bank with data, and says why
        status, _, html = self.request("/banks")
        self.assertIn('href="/banks/data/test-a"', html)
        status, _, html = self.request("/banks/edit/test-a")
        self.assertIn('href="/banks/data/test-a"', html)
        self.assertEqual(self.request("/banks/data/test-z")[0], 404)

    def test_exports_start_jobs(self):
        status, headers, _ = self.post("/banks/data/test-b/export-data", {})
        self.assertEqual(status, 303)
        self.assertEqual(self.started[-1]["request"], {"command": ["bank", "export-data"],
                                                       "options": {"bank_id": "test-b"}})
        status, headers, _ = self.post("/banks/data/test-b/export-config", {})
        self.assertEqual(status, 303)
        request = self.started[-1]["request"]
        self.assertEqual((request["command"], request["options"]["bank_ids"], request["options"]["masked"]),
                         (["bank", "export"], ["test-b"], True))
        out = Path(request["options"]["out"])
        self.assertEqual(out.parent.parent, self.runtime / "console" / "exports")
        self.assertEqual(stat.S_IMODE(os.stat(out.parent).st_mode), 0o700)

    def finished_job(self, files, outcome="ok"):
        job_id = uuid.uuid4().hex
        jobs = self.runtime / "console" / "jobs"
        jobs.mkdir(parents=True, exist_ok=True)
        (jobs / f"{job_id}.json").write_text(json.dumps({"id": job_id, "command": ["bank", "export-data"],
                                                          "user": "admin", "started": "t", "pid": 1,
                                                          "process_start": "0", "cleanup": [], "request": {}}))
        (jobs / f"{job_id}.jsonl").write_text(json.dumps({"event": "result", "outcome": outcome, "exit_code": 0,
                                                           "files": files}) + "\n")
        return job_id

    def test_downloads_only_what_a_finished_job_reported(self):
        archive = self.runtime / "backups" / "bank-test-b-1" / "test-b.zip"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"archive bytes")
        os.chmod(archive, 0o600)
        files = [{"kind": "bank-archive", "path": str(archive)},
                 {"kind": "bank-archive", "path": str(self.runtime / "settings.env")},
                 {"kind": "bank-archive", "path": "/etc/passwd"},
                 {"kind": "bank-archive", "path": str(self.runtime / "backups" / "gone.zip")},
                 {"kind": "bank-archive", "path": str(self.runtime / "backups" / ".." / "secrets.env")}]
        job_id = self.finished_job(files)
        status, headers, html = self.request(f"/jobs/{job_id}")
        self.assertIn(f'href="/jobs/{job_id}/files/0"', html)
        self.assertNotIn(f'href="/jobs/{job_id}/files/1"', html)
        status, headers, content = self.request(f"/jobs/{job_id}/files/0")
        self.assertEqual(status, 200)
        self.assertEqual(content, "archive bytes")
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="test-b.zip"')
        for n in ("1", "2", "3", "4", "5", "x", "-1"):
            self.assertEqual(self.request(f"/jobs/{job_id}/files/{n}")[0], 404, n)
        failed = self.finished_job([{"kind": "bank-archive", "path": str(archive)}], outcome="failed")
        self.assertEqual(self.request(f"/jobs/{failed}/files/0")[0], 404)
        import socket
        cookie = "; ".join(f"{c.name}={c.value}" for c in self.jar)
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:  # http.client never reads it
            sock.sendall(f"HEAD /jobs/{job_id}/files/0 HTTP/1.0\r\nHost: 127.0.0.1\r\nCookie: {cookie}\r\n\r\n"
                         .encode())
            received = b""
            while chunk := sock.recv(65536):
                received += chunk
        head, _, rest = received.partition(b"\r\n\r\n")
        self.assertIn(b"Content-Length: 13", head)
        self.assertEqual(rest, b"")  # no body for HEAD
        odd = self.finished_job(["not an object", {"kind": "bank-archive", "path": str(archive)}])
        self.assertEqual(self.request(f"/jobs/{odd}/files/0")[0], 404)
        job = {"status": "ok", "result": {"files": [{"kind": "bank-archive", "path": str(archive)}]}}
        self.assertEqual(bank_data_page.downloadable(self.install, job, "0"), archive.resolve())
        self.assertIsNone(bank_data_page.downloadable(self.install, job, "²"))  # str.isdigit, but no index

    def test_only_masked_configuration_is_downloadable(self):
        exports = self.runtime / "console" / "exports" / "a"
        exports.mkdir(parents=True)
        for name in ("plain.json", "masked.json"):
            (exports / name).write_text("[]")
        job_id = self.finished_job([{"kind": "banks-entry", "path": str(exports / "plain.json")},
                                    {"kind": "banks-entry-masked", "path": str(exports / "masked.json")}])
        self.assertEqual(self.request(f"/jobs/{job_id}/files/0")[0], 404)  # webhook URLs and header values in it
        self.assertEqual(self.request(f"/jobs/{job_id}/files/1")[0], 200)

    def test_the_connection_closes_after_an_upload(self):
        import socket
        status, _, html = self.request("/banks/data/test-b")
        data = body([("csrf", self.csrf(html)), ("archive", "a.zip", ZIP)])
        cookie = "; ".join(f"{c.name}={c.value}" for c in self.jar)
        upload = (f"POST /banks/data/test-b/import HTTP/1.1\r\nHost: 127.0.0.1\r\nCookie: {cookie}\r\n"
                  f"Content-Type: multipart/form-data; boundary={BOUNDARY}\r\nContent-Length: {len(data)}\r\n"
                  "\r\n").encode() + data
        follow = f"GET /banks HTTP/1.1\r\nHost: 127.0.0.1\r\nCookie: {cookie}\r\n\r\n".encode()
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(upload + follow)
            received = b""
            while chunk := sock.recv(65536):
                received += chunk
        self.assertEqual(received.count(b"HTTP/1.0 "), 1, received[:300])
        self.assertEqual(self.uploads_left(), [])

    def test_import(self):
        status, _, html = self.upload("/banks/data/test-a/import", [("archive", "a.zip", ZIP), ("confirm", "yes")])
        self.assertEqual(status, 400)
        self.assertIn("holds data", html)
        self.assertIn('href="#import"', html)
        self.assertIn('id="import"', html)  # the error summary's link has its target
        status, _, html = self.upload("/banks/data/test-b/import", [("archive", "a.zip", ZIP)])
        self.assertEqual(status, 400)
        self.assertIn('id="confirm-error"', html)
        status, _, html = self.upload("/banks/data/test-b/import", [("archive", "a.txt", b"not a zip"),
                                                                    ("confirm", "yes")])
        self.assertEqual(status, 400)
        self.assertIn('id="archive-error"', html)
        self.assertEqual((self.started, self.uploads_left()), ([], []))
        status, headers, _ = self.upload("/banks/data/test-b/import", [("archive", "a.zip", ZIP), ("confirm", "yes")])
        self.assertEqual(status, 303)
        request, cleanup = self.started[-1]["request"], self.started[-1]["cleanup"]
        self.assertEqual((request["command"], request["options"]["bank_id"], request["confirm"]),
                         (["bank", "import-data"], "test-b", ["import-data"]))
        archive = Path(request["options"]["archive"])
        self.assertEqual(archive.read_bytes(), ZIP)
        self.assertEqual(cleanup, [str(archive.parent)])
        self.assertEqual(stat.S_IMODE(os.stat(archive.parent).st_mode), 0o700)

    def test_repair(self):
        status, _, _ = self.post("/banks/data/test-b/repair-check", {})
        self.assertEqual(status, 303)
        self.assertEqual(self.started[-1]["request"], {"command": ["bank", "repair"],
                                                       "options": {"bank_id": "test-b", "dry_run": True}})
        status, _, html = self.post("/banks/data/test-b/repair", {})
        self.assertEqual(status, 200)  # a confirmation first
        self.assertEqual(len(self.started), 1)
        request = json.loads(__import__("html").unescape(re.search(r'name="request" value="([^"]+)"', html).group(1)))
        self.assertEqual(request, {"command": ["bank", "repair"], "options": {"bank_id": "test-b"}, "confirm": []})

    def test_documents(self):
        status, headers, page = self.upload("/banks/data/test-b/documents", [
            ("file-0", "policy.md", "# Policy\nRule one.\n".encode()), ("id-0", "policy"),
            ("timestamp-0", "2026-10-01T00:00:00Z"), ("tags-0", "policy, hr"), ("context-0", "company policy"),
            ("file-1", "glossary.txt", "Glossar: Begriff ✓".encode()), ("id-1", ""),
            ("verify", "yes")])
        self.assertEqual(status, 303, page)
        request, cleanup = self.started[-1]["request"], self.started[-1]["cleanup"]
        self.assertEqual((request["command"], request["options"]["bank_id"], request["options"]["verify"]),
                         (["ingest"], "test-b", True))
        manifest = Path(request["options"]["manifest"])
        entries = json.loads(manifest.read_text())
        self.assertEqual(entries[0], {"file": entries[0]["file"], "document_id": "policy",
                                      "timestamp": "2026-10-01T00:00:00Z", "tags": ["policy", "hr"],
                                      "context": "company policy"})
        self.assertEqual(entries[1], {"file": entries[1]["file"], "document_id": "glossary.txt"})
        self.assertEqual((manifest.parent / entries[1]["file"]).read_text(), "Glossar: Begriff ✓")
        self.assertEqual(cleanup, [str(manifest.parent)])

    def test_documents_are_checked_before_anything_is_sent(self):
        cases = (([("file-0", "a.txt", b"\xff\xfe bad")], "file-0", "UTF-8"),
                 ([("file-0", "a.txt", b"  \n")], "file-0", "empty"),
                 ([("file-0", "a.txt", b"x"), ("id-0", "same"), ("file-1", "b.txt", b"y"), ("id-1", "same")],
                  "id-1", "twice"),
                 ([("id-0", "no file")], "file-0", "choose a file"),
                 ([], "file-0", "at least one document"))
        for parts, field, text in cases:
            with self.subTest(text):
                status, _, html = self.upload("/banks/data/test-b/documents", parts)
                self.assertEqual(status, 400, html)
                self.assertIn(f'id="{field}-error"', html)
                self.assertIn(text, html)
        blank = self.runtime / "blank-name"
        blank.write_text("x")
        entries, errors = bank_data_page.check_documents({}, {"file-0": [uploads.Upload("file-0", "  ", blank, 1)]})
        self.assertEqual((entries, list(errors)), ([], ["id-0"]))  # no id, and no file name to take it from
        with mock.patch.object(bank_data_page, "MAX_DOCUMENT_BYTES", 10):
            status, _, html = self.upload("/banks/data/test-b/documents", [("file-0", "a.txt", b"x" * 11)])
            self.assertEqual(status, 400)
            self.assertIn("larger than", html)
        self.assertEqual((self.started, self.uploads_left()), ([], []))

    def test_an_upload_needs_a_session_and_the_form_token(self):
        status, _, _ = self.upload("/banks/data/test-b/import", [("csrf", "wrong"), ("archive", "a.zip", ZIP),
                                                                 ("confirm", "yes")], csrf=False)
        self.assertEqual(status, 403)
        self.request("/logout", {"csrf": self.csrf(self.request("/banks")[2])})
        with mock.patch.object(server.uploads, "read", wraps=server.uploads.read) as reader:
            status, headers, _ = self.upload("/banks/data/test-b/import", [("csrf", "x"), ("archive", "a.zip", ZIP)],
                                             csrf=False)
        self.assertEqual((status, headers.get("Location")), (303, "/login"))
        self.assertFalse(reader.called)  # a body is read only for a signed-in session
        self.assertEqual((self.started, self.uploads_left()), ([], []))

    def test_uploads_are_refused_elsewhere_and_when_too_large(self):
        status, _, _ = self.upload("/banks/new", [("bank_id", "test-x")])
        self.assertEqual(status, 415)
        with mock.patch.dict(server.UPLOAD_LIMITS, {"documents": 100}):
            status, _, _ = self.upload("/banks/data/test-b/documents", [("file-0", "a.txt", b"x" * 200)])
        self.assertEqual(status, 413)
        self.assertEqual((self.started, self.uploads_left()), ([], []))
