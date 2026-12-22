"""The Backups page (guide Phase 7.11): the backups, backing up now, restoring from a listed or uploaded backup
with both confirmations, snapshots, and the upgrade with its shape differences accepted line by line."""
import html
import io
import os
import json
import re
import stat
import zipfile
from pathlib import Path
from unittest import mock

from synedara_cli.util import read_env, write_env
from synedara_console import backups_page

from .test_bank_data_page import ZIP
from .test_console import ConsoleHarness
from .test_uploads import BOUNDARY, body


def zipped(entries, links=()):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        for name, content in entries.items():
            z.writestr(name, content)
        for name in links:
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o120777 << 16)  # a symbolic link
            z.writestr(info, "/etc/passwd")
    return data.getvalue()


class BackupsPageTest(ConsoleHarness):
    def setUp(self):
        super().setUp()
        settings = read_env(self.runtime / "settings.env")
        write_env(self.runtime / "settings.env", {**settings, "SYNEDARA_CONSOLE_PORT": str(self.port)})
        backups = self.runtime / "backups"
        for name, manifest, files in (
                ("20261030T030000Z", {"created": "20261030T030000Z", "method": "logical",
                                         "parts": ["engine.zip"]}, {"engine.zip": b"x" * 2048}),
                ("20261031T010000Z", {"created": "20261031T010000Z", "method": "cold",
                                         "parts": ["engine-pg0"]}, {"engine-pg0/base": b"y" * 4096}),
                ("bank-test-a-2026-10-29T10-00-00", None, {"test-a.zip": b"z" * 100}),
                ("upgrade-2026-10-28T10-00-00", None, {"snapshot-before.json": b"{}"})):
            folder = backups / name
            for path, content in files.items():
                (folder / path).parent.mkdir(parents=True, exist_ok=True)
                (folder / path).write_bytes(content)
            if manifest:
                (folder / "manifest.json").write_text(json.dumps(manifest))
        for age, name in enumerate(("20261031T010000Z", "20261030T030000Z", "bank-test-a-2026-10-29T10-00-00",
                                    "upgrade-2026-10-28T10-00-00")):
            os.utime(backups / name, (1_800_000_000 - age * 3600,) * 2)  # newest first, by time
        (backups / "snapshots").mkdir()
        for name in ("2026-10-30T09-00-00.json", "2026-10-31T09-00-00.json"):
            (backups / "snapshots" / name).write_text("{}")
        self.started, self.states = [], {}
        for name, effect in (("start", self.record), ("status", lambda install, job_id, after=0: self.states.get(job_id))):
            patcher = mock.patch.object(backups_page.jobs, name, side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(backups_page, "current_banks", return_value=[("test-a", 3, 40), ("test-b", 0, 0)])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_up_account()

    def record(self, install, request, user, cleanup=()):
        entry = {"request": request, "cleanup": [str(c) for c in cleanup]}
        if request["options"].get("accept_diff"):
            entry["accepted"] = Path(request["options"]["accept_diff"]).read_text()
        self.started.append(entry)
        job_id = f"{len(self.started):032x}"
        self.states[job_id] = {"id": job_id, "status": "running", "command": request["command"], "result": None,
                               "events": [], "count": 0}
        return job_id

    def post(self, path, fields):
        status, _, page = self.request("/backups")
        return self.request(path, {"csrf": self.csrf(page), **fields})

    def confirmed(self, page):
        return json.loads(html.unescape(re.search(r'name="request" value="([^"]+)"', page).group(1)))

    def upload(self, parts):
        import urllib.error
        import urllib.request
        status, _, page = self.request("/backups")
        data = body([("csrf", self.csrf(page))] + parts)
        req = urllib.request.Request(f"{self.scheme}://127.0.0.1:{self.port}/backups/upload", data=data,
                                     headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"})
        try:
            with self.opener.open(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, dict(e.headers), e.read().decode()

    def test_the_list(self):
        status, _, page = self.request("/backups")
        self.assertEqual(status, 200)
        rows = re.findall(r'<tr><th scope="row">([^<]+)</th>', page)
        self.assertEqual(rows[:4], ["20261031T010000Z", "20261030T030000Z", "bank-test-a-2026-10-29T10-00-00",
                                    "upgrade-2026-10-28T10-00-00"])
        status, _, page = self.request("/backups")
        for text in ("20261030T030000Z", "logical", "cold", "bank", "upgrade", "2.1 KiB", "4.1 KiB"):
            self.assertIn(text, page)
        self.assertIn('href="/backups"', page)  # in the navigation
        (self.runtime / "backups" / "20261030T030000Z" / "manifest.json").write_text("[]")
        self.assertEqual(self.request("/backups")[0], 200)  # an odd manifest is no broken page

    def test_back_up_now(self):
        status, _, _ = self.post("/backups/backup", {"kind": "logical"})
        self.assertEqual(status, 303)
        self.assertEqual(self.started[-1]["request"], {"command": ["backup"], "options": {}})
        status, _, page = self.post("/backups/backup", {"kind": "cold"})
        self.assertEqual(status, 200)
        self.assertIn("stack stops briefly", page)
        self.assertEqual(self.confirmed(page)["options"], {"cold": True})
        self.assertEqual(len(self.started), 1)

    def test_restore_from_a_listed_backup_with_both_confirmations(self):
        status, _, page = self.post("/backups/restore", {"source": "20261030T030000Z"})
        self.assertEqual(status, 200)
        for text in ("engine.zip", "test-a", "40", "saved first", "REPLACES"):
            self.assertIn(text, page)
        self.assertEqual(self.started, [])
        status, headers, _ = self.request("/backups/restore/apply", {"csrf": self.csrf(page),
                                                                     "source": "20261030T030000Z"})
        self.assertEqual(status, 303)
        request = self.started[-1]["request"]
        self.assertEqual((request["command"], request["confirm"]), (["restore"], ["restore"]))  # not release-workers
        self.assertEqual(request["options"]["source"], str(self.runtime / "backups" / "20261030T030000Z"))
        job_id = headers["Location"].rsplit("/", 1)[1]
        self.states[job_id].update(status="ok", result={"outcome": "ok", "confirmations": [
            {"key": "release-workers", "question": "Release them back to pending, for this engine (w1) to run?",
             "confirmed": False}]}, events=[{"event": "line", "text": "  tasks still claimed by other worker ids: "
                                                                       "old-host (3 task(s))"}])
        status, _, page = self.request(headers["Location"])
        self.assertIn("old-host (3 task(s))", page)
        status, _, listing = self.request("/backups")
        self.assertIn(f'href="/backups/restore/{job_id}"', listing)  # the last restore stays at hand
        status, _, _ = self.request("/backups/release", {"csrf": self.csrf(page)})
        self.assertEqual(self.started[-1]["request"], {"command": ["release-workers"], "options": {},
                                                       "confirm": ["release-workers"]})
        elsewhere = self.runtime / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "engine.zip").write_bytes(ZIP)  # restorable, but not a listed backup
        other = self.runtime / "backups" / "copied-by-hand"
        other.mkdir()
        (other / "engine.zip").write_bytes(ZIP)  # under backups/, but no backup this page lists as restorable
        for source in ("../secrets.env", "bank-test-a-2026-10-29T10-00-00", "nope", "../elsewhere", "copied-by-hand"):
            status, _, _ = self.post("/backups/restore", {"source": source})
            self.assertEqual(status, 400, source)

    def test_restore_from_an_uploaded_backup(self):
        folder_zip = zipped({"2026-10-31T05-00-00/manifest.json": json.dumps({"method": "logical",
                                                                              "parts": ["engine.zip"]}),
                             "2026-10-31T05-00-00/engine.zip": ZIP.decode("latin-1")})
        status, _, page = self.upload([("kind", "folder"), ("archive", "backup.zip", folder_zip)])
        self.assertEqual(status, 200, page)
        self.assertIn("engine.zip", page)
        upload = re.search(r'name="upload" value="([0-9a-f]+)"', page).group(1)
        status, _, _ = self.request("/backups/restore/apply", {"csrf": self.csrf(page), "upload": upload})
        self.assertEqual(status, 303)
        started = self.started[-1]
        source = Path(started["request"]["options"]["source"])
        self.assertTrue((source / "engine.zip").exists())
        self.assertEqual(started["cleanup"], [str(source.parent)])
        self.assertEqual(stat.S_IMODE(source.parent.stat().st_mode), 0o700)
        self.assertTrue(source.parent.name.startswith("restoring-"))  # claimed by its job: never swept
        old = 1_000_000_000
        os.utime(source.parent, (old, old))
        backups_page.sweep_uploads(self.install)
        self.assertTrue(source.exists())
        status, _, _ = self.request("/backups/restore/apply", {"csrf": self.csrf(page), "upload": upload})
        self.assertEqual(status, 400)  # one restore per upload
        engine_zip = zipped({"backup.sql": "data"})
        with mock.patch.object(backups_page.shutil, "copyfile", side_effect=AssertionError("copied")):
            status, _, page = self.upload([("kind", "engine-zip"), ("archive", "engine.zip", engine_zip)])
        self.assertEqual(status, 200, page)
        upload = re.search(r'name="upload" value="([0-9a-f]+)"', page).group(1)
        self.request("/backups/restore/apply", {"csrf": self.csrf(page), "upload": upload})
        self.assertEqual((Path(self.started[-1]["request"]["options"]["source"]) / "engine.zip").read_bytes(),
                         engine_zip)  # kept as it is: the engine's own archive

    def test_unsafe_uploads_are_refused_and_kept_nowhere(self):
        corrupt = bytearray(zipped({"engine.zip": "x" * 200}))
        corrupt[40:44] = b"XXXX"  # inside the member's data: a bad CRC
        for kind, archive, text in (
                ("folder", bytes(corrupt), "cannot be unpacked"),
                ("folder", zipped({"engine.zip": "x", "engine.zip/inner": "y"}), "cannot be unpacked"),
                ("folder", zipped({"../evil": "x"}), "outside"),
                ("folder", zipped({"/etc/evil": "x"}), "outside"),
                ("folder", zipped({"engine.zip": "x"}, links=["auth-data/link"]), "link"),
                ("folder", zipped({"notes.txt": "x"}), "no engine.zip"),
                ("folder", b"not a zip", "not a .zip"),
                ("engine-zip", b"not a zip", "not a .zip")):
            with self.subTest(text):
                status, _, page = self.upload([("kind", kind), ("archive", "b.zip", archive)])
                self.assertEqual(status, 400, page)
                self.assertIn(text, page)
        self.assertEqual(list((self.runtime / "console").glob("restore-*")), [])
        self.assertEqual(list((self.runtime / "console").glob("uploads-*")), [])

    def test_unpacked_files_keep_their_modes_and_mac_extras_are_ignored(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as z:
            for name, mode in (("b/engine-pg0/bin/postgres", 0o755), ("b/engine-pg0/data/PG_VERSION", 0o600),
                               ("b/engine-pg0/bin/evil", 0o4755)):
                info = zipfile.ZipInfo(name)
                info.external_attr = (0o100000 | mode) << 16
                z.writestr(info, "x")
            z.writestr("__MACOSX/b/._postgres", "resource fork")
        status, _, page = self.upload([("kind", "folder"), ("archive", "b.zip", data.getvalue())])
        self.assertEqual(status, 200, page)
        upload = re.search(r'name="upload" value="([0-9a-f]+)"', page).group(1)
        source = backups_page.uploaded_source(self.install, upload)
        modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in source.rglob("*") if p.is_file()}
        self.assertEqual(modes, {"postgres": 0o755, "PG_VERSION": 0o600, "evil": 0o755})  # never setuid
        self.assertFalse((source / "__MACOSX").exists())

    def test_snapshots(self):
        status, _, _ = self.post("/backups/snapshot", {})
        request = self.started[-1]["request"]
        self.assertEqual((request["command"], request["options"]["action"]), (["snapshot"], "take"))
        self.assertEqual(Path(request["options"]["paths"][0]).parent, self.runtime / "backups" / "snapshots")
        status, _, _ = self.post("/backups/compare", {"baseline": "2026-10-30T09-00-00.json",
                                                      "candidate": "2026-10-31T09-00-00.json"})
        self.assertEqual(status, 303)
        request = self.started[-1]["request"]
        self.assertEqual(request["options"]["paths"], [str(self.runtime / "backups" / "snapshots" / n)
                                                       for n in ("2026-10-30T09-00-00.json", "2026-10-31T09-00-00.json")])
        status, _, _ = self.post("/backups/compare", {"baseline": "../../settings.env",
                                                      "candidate": "2026-10-31T09-00-00.json"})
        self.assertEqual(status, 400)

    def test_upgrade_and_accepting_its_shape_differences(self):
        self.install.save_state(engine_image=read_env(self.runtime / "settings.env").get("SYNEDARA_ENGINE_IMAGE_PIN")
                                or self.install.pins()["SYNEDARA_ENGINE_IMAGE_PIN"])
        status, _, page = self.request("/backups")
        self.assertIn('action="/backups/upgrade"', page)  # the upgrade itself says when there is nothing to do
        self.install.save_state(engine_image="ghcr.io/vectorize-io/hindsight:0.10.3@sha256:" + "3" * 64)
        status, _, page = self.request("/backups")
        self.assertIn("0.10.3", page)
        status, _, page = self.post("/backups/upgrade", {})
        self.assertEqual(status, 200)
        self.assertIn("restores the backup", page)
        self.assertEqual(self.confirmed(page)["command"], ["upgrade"])
        shape = ["test-a: config.retain_mode changed shape", "test-b: config.x changed shape"]
        (self.runtime / "last-upgrade.json").write_text(json.dumps({
            "time": "t", "from": "a", "to": "b", "outcome": "rolled back", "counts": [], "shape": shape}))
        status, _, page = self.request("/backups")
        boxes = re.findall(r'<input type="checkbox" id="(shape-[0-9a-f]+)"', page)
        self.assertEqual(len(boxes), 2)
        status, _, page = self.post("/backups/upgrade-accept", {boxes[0]: "yes"})
        self.assertEqual(status, 200)  # a confirmation first: it is a full upgrade
        self.assertIn(shape[0], page)
        lines = re.search(r'name="lines" value="([^"]+)"', page).group(1)
        status, _, _ = self.request("/backups/upgrade-accept/apply", {"csrf": self.csrf(page),
                                                                      "lines": html.unescape(lines)})
        self.assertEqual(status, 303)
        started = self.started[-1]
        self.assertEqual(started["request"]["command"], ["upgrade"])
        self.assertEqual(started["accepted"], shape[0] + "\n")  # exactly the ticked line; the other fails it
        self.assertEqual(started["cleanup"], [started["request"]["options"]["accept_diff"]])
