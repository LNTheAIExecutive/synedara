"""The Console's upload reader (guide Phase 7.6): multipart/form-data streamed to files with limits, nothing
kept from a refused upload."""
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synedara_console import uploads

BOUNDARY = "----synedara-test-boundary-1234"


def body(parts, boundary=BOUNDARY):
    """parts: (name, value) for a field, (name, filename, bytes) for a file."""
    out = b""
    for part in parts:
        out += f"--{boundary}\r\n".encode()
        if len(part) == 2:
            out += f'Content-Disposition: form-data; name="{part[0]}"\r\n\r\n'.encode() + part[1].encode() + b"\r\n"
        else:
            out += (f'Content-Disposition: form-data; name="{part[0]}"; filename="{part[1]}"\r\n'
                    "Content-Type: application/octet-stream\r\n\r\n").encode() + part[2] + b"\r\n"
    return out + f"--{boundary}--\r\n".encode()


class UploadReaderTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def read(self, data, content_type=f"multipart/form-data; boundary={BOUNDARY}", **limits):
        limits = {"max_file_bytes": 1024, **limits}
        return uploads.read(io.BytesIO(data), len(data), content_type, self.folder, **limits)

    def test_fields_and_files(self):
        data = body([("csrf", "token"), ("note", "two\r\nlines"), ("doc", "a.txt", b"first\r\n--not-a-boundary"),
                     ("doc", "../../b.md", "zweite Datei ✓".encode()), ("doc", "", b"")])
        for chunk in (7, 64, 65536):  # a delimiter split across reads is still found
            with self.subTest(chunk=chunk), mock.patch.object(uploads, "CHUNK", chunk):
                for item in self.folder.iterdir():
                    item.unlink()
                fields, files = self.read(data)
                self.assertEqual(fields, {"csrf": "token", "note": "two\nlines"})
                self.assertEqual([(f.filename, f.size) for f in files["doc"]],
                                 [("a.txt", len(b"first\r\n--not-a-boundary")),
                                  ("b.md", len("zweite Datei ✓".encode()))])  # no path part; no empty input
                self.assertEqual(files["doc"][0].path.read_bytes(), b"first\r\n--not-a-boundary")
                self.assertEqual(files["doc"][1].path.parent, self.folder)
                self.assertEqual(stat.S_IMODE(os.stat(files["doc"][0].path).st_mode), 0o600)

    def test_refusals_keep_nothing(self):
        cases = {
            "too large": (body([("doc", "a.txt", b"x" * 2048)]), "larger than"),
            "ends early": (body([("doc", "a.txt", b"abc")])[:-30], "ended early"),
            "field not UTF-8": (body([("csrf", "x")]).replace(b"x\r\n", b"\xff\r\n"), "UTF-8"),
            "no boundary": (body([("csrf", "x")]), "boundary"),
            "fields too large": (body([("note", "y" * 3000)]), "fields"),
        }
        for name, (data, text) in cases.items():
            with self.subTest(name):
                content_type = "multipart/form-data" if name == "no boundary" else None
                with self.assertRaisesRegex(uploads.UploadError, text):
                    if content_type:
                        self.read(data, content_type=content_type)
                    else:
                        self.read(data, max_field_bytes=2048)
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_too_many_parts(self):
        data = body([(f"f{i}", "v") for i in range(uploads.MAX_PARTS + 1)])
        with self.assertRaisesRegex(uploads.UploadError, "parts"):
            self.read(data)


if __name__ == "__main__":
    unittest.main()
