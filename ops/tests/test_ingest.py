"""`synedara ingest` (guide 6.8): manifest validation, replace by document id, per-document results,
exit status, `--verify`."""
import json

from .test_cli_operations import Base


class IngestTest(Base):
    def setUp(self):
        super().setUp()
        self.docs = self.runtime / "docs"
        (self.docs / "sub").mkdir(parents=True)
        (self.docs / "policy.md").write_text("# Policy\n\nVersion 1.\n")
        (self.docs / "sub" / "glossary.md").write_text("Term: meaning.\n")

    def manifest(self, entries):
        path = self.docs / "manifest.json"
        path.write_text(json.dumps(entries))
        return path

    def entries(self):
        return [{"file": "policy.md", "document_id": "doc-policy", "timestamp": "2026-10-01T09:00:00Z",
                 "tags": ["canonical"], "context": "house policy"},
                {"file": "sub/glossary.md", "document_id": "doc-glossary"}]

    def ingest(self, *extra, entries=None):
        return self.cli("ingest", "test-a", str(self.manifest(entries or self.entries())), *extra, runner=None)

    def test_documents_are_retained_with_their_id_and_replace(self):
        code, out, err = self.ingest()
        self.assertEqual(code, 0, err)
        items = self.engine.items["test-a"]
        self.assertEqual(items["doc-policy"], {"content": "# Policy\n\nVersion 1.\n", "document_id": "doc-policy",
                                               "update_mode": "replace", "timestamp": "2026-10-01T09:00:00Z",
                                               "tags": ["canonical"], "context": "house policy"})
        self.assertEqual(items["doc-glossary"], {"content": "Term: meaning.\n", "document_id": "doc-glossary",
                                                 "update_mode": "replace"})
        posts = [r for r in self.engine.requests if r[0] == "POST" and r[1].endswith("/memories")]
        self.assertTrue(all(r[3]["async"] is False and len(r[3]["items"]) == 1 for r in posts))
        self.assertIn("OK      doc-policy", out)
        self.assertIn("2 of 2 document(s) ingested into test-a", out)
        # a rerun with a changed file replaces in place: still one document per id
        (self.docs / "policy.md").write_text("# Policy\n\nVersion 2.\n")
        self.assertEqual(self.ingest()[0], 0)
        self.assertEqual(sorted(self.engine.docs["test-a"]), ["doc-glossary", "doc-policy"])
        self.assertIn("Version 2", self.engine.docs["test-a"]["doc-policy"])

    def test_bank_must_be_listed(self):
        code, out, err = self.cli("ingest", "test-z", str(self.manifest(self.entries())), runner=None)
        self.assertEqual(code, 1)
        self.assertIn("synedara configure --bank test-z", err)
        self.assertEqual([r for r in self.engine.requests if r[0] == "POST"], [])

    def test_manifest_checked_before_anything_is_sent(self):
        bad = self.entries() + [{"file": "missing.md", "document_id": "doc-x"},
                                {"file": "policy.md", "document_id": "doc-policy"},
                                {"file": "policy.md", "document_id": "doc-y", "tags": "one", "title": "t"}]
        code, out, err = self.ingest(entries=bad)
        self.assertEqual(code, 1)
        for text in ("nothing was ingested", "doc-x: cannot read", "document_id 'doc-policy' listed twice",
                     "doc-y: tags must be a list", "unknown key 'title'"):
            self.assertIn(text, err)
        self.assertEqual([r for r in self.engine.requests if r[0] == "POST"], [])

    def test_one_failure_does_not_stop_the_rest_and_exits_1(self):
        self.engine.fail_documents = {"doc-policy"}
        code, out, err = self.ingest()
        self.assertEqual(code, 1)
        self.assertIn("FAILED  doc-policy: POST /v1/default/banks/test-a/memories returned HTTP 500", out)
        self.assertIn("OK      doc-glossary", out)
        self.assertIn("1 of 2 document(s) ingested into test-a; 1 failed", out)

    def test_an_answer_that_is_not_json_does_not_stop_the_rest(self):
        self.engine.garbled_documents = {"doc-policy"}
        code, out, err = self.ingest()
        self.assertEqual(code, 1)
        self.assertIn("FAILED  doc-policy:", out)
        self.assertIn("not JSON: '<html>proxy page</html>'", out)
        self.assertIn("OK      doc-glossary", out)
        self.assertNotIn("Traceback", err)

    def test_a_broken_answer_does_not_stop_the_rest(self):
        self.engine.truncated_documents = {"doc-policy"}
        code, out, err = self.ingest()
        self.assertEqual(code, 1)
        self.assertIn("FAILED  doc-policy: POST /v1/default/banks/test-a/memories failed:", out)
        self.assertIn("OK      doc-glossary", out)
        self.assertNotIn("Traceback", err)

    def test_more_manifest_refusals(self):
        (self.docs / "empty.md").write_text("  \n")
        (self.docs / "latin1.md").write_bytes("caf\xe9".encode("latin-1"))
        outside = self.runtime / "outside.md"
        outside.write_text("elsewhere\n")
        code, out, err = self.ingest(entries=[{"file": "empty.md", "document_id": "doc-e"},
                                              {"file": "latin1.md", "document_id": "doc-l"},
                                              {"file": str(outside), "document_id": "doc-o"}])
        self.assertEqual(code, 1)
        for text in ("doc-e:", "is empty", "doc-l: cannot read", "doc-o: file must be a path relative to the manifest"):
            self.assertIn(text, err)
        path = self.docs / "manifest.json"
        path.write_text(json.dumps({"file": "policy.md", "document_id": "doc-p"}))
        code, out, err = self.cli("ingest", "test-a", str(path), runner=None)
        self.assertEqual(code, 1)
        self.assertIn("expected a non-empty JSON list", err)
        self.assertEqual([r for r in self.engine.requests if r[0] == "POST"], [])

    def test_verify(self):
        code, out, err = self.ingest("--verify")
        self.assertEqual(code, 0, err)
        self.assertIn("OK      doc-policy (21 characters, replaced in place, verified)", out)
        gets = [r for r in self.engine.requests if r[0] == "GET" and "/documents/" in r[1]]
        self.assertEqual([r[1] for r in gets], ["/v1/default/banks/test-a/documents/doc-policy",
                                                "/v1/default/banks/test-a/documents/doc-glossary"])
        self.engine.stored_text = lambda text: text.replace("Version", "Versoin")
        code, out, err = self.ingest("--verify")
        self.assertEqual(code, 1)
        self.assertIn("FAILED  doc-policy: stored text differs from the file (first difference at character 14", out)
        self.engine.stored_text = None
        code, out, err = self.ingest("--verify")
        self.assertEqual(code, 1)
        self.assertIn("cannot be verified: the bank keeps no document text", out)
