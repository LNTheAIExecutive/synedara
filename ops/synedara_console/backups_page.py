"""The Backups page (guide Phase 7.11): the backups, backing up now, restoring from a listed or uploaded backup
(what will be replaced shown first; the current data saved first; other worker ids' tasks released after a second
confirmation), snapshots, and the upgrade with its shape differences accepted line by line. Every step is the
CLI's own: restore and upgrade run whole, nothing of them is skipped from here.
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import time
import zipfile
from datetime import datetime
from html import escape
from pathlib import Path

from synedara_cli.api import Api
from synedara_cli.util import SynedaraError, write_text_atomic
from . import auth, jobs, pages

SNAPSHOT = re.compile(r"^[0-9T:.-]+\.json$")
UPLOAD = re.compile(r"^[0-9a-f]{32}$")
UPLOAD_HOURS = 1  # an uploaded backup not restored within this is deleted
RESTORE_PARTS = ("engine.zip", "engine-pg0", "auth-data")
MAX_ENTRIES = 1_000_000
IGNORED = ("__MACOSX", ".DS_Store")  # what macOS adds to a zip


def size_of(path):
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def shown_size(size):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1024


def backups(install):
    """[(name, time, kind, size)], newest first: every folder under backups/ but snapshots/."""
    root = install.runtime / "backups"
    rows = []
    for folder in sorted(root.iterdir() if root.is_dir() else [], key=lambda p: p.stat().st_mtime, reverse=True):
        if not folder.is_dir() or folder.name == "snapshots":
            continue
        kind, when = "other", folder.name
        if folder.name.startswith("bank-"):
            kind = "bank"
        elif folder.name.startswith("upgrade-"):
            kind = "upgrade"
        try:
            manifest = json.loads((folder / "manifest.json").read_text())
        except (OSError, ValueError):
            manifest = None
        if isinstance(manifest, dict):
            kind, when = str(manifest.get("method", kind)), str(manifest.get("created", when))
        rows.append((folder.name, when, kind, size_of(folder)))
    return rows


def snapshots(install):
    root = install.runtime / "backups" / "snapshots"
    return sorted((p.name for p in root.glob("*.json")), reverse=True) if root.is_dir() else []


def current_banks(install):
    """[(bank, documents, memories)] for what a restore replaces; unknown counts when the engine is down."""
    try:
        base = Api.for_install(install)
        api = Api(base.base, base.token, timeout=5)
        rows = []
        for bank in install.banks():
            stats = api.bank_stats(bank["id"])
            rows.append((bank["id"], stats.get("total_documents", 0), stats.get("total_nodes", 0)))
        return rows
    except (SynedaraError, KeyError):
        return [(bank["id"], "?", "?") for bank in install.banks()]


def shape_key(line):
    return "shape-" + hashlib.sha256(line.encode()).hexdigest()[:16]


def last_restore(install):
    path = install.runtime / "console" / "last-restore"
    try:
        return path.read_text().strip()
    except OSError:
        return None


def page(user, csrf, install, errors=None):
    errors = errors or {}
    sweep_uploads(install)

    def form(action, inner, button, multipart=False, look=""):
        kind = ' enctype="multipart/form-data"' if multipart else ""
        return (f'<form method="post" action="/backups/{action}"{kind} novalidate>{pages.hidden(csrf)}{inner}'
                f'<button type="submit"{look}>{escape(button)}</button></form>')
    quiet = ' class="secondary"'
    rows = backups(install)
    restorable = [(name, f"{name} ({kind})") for name, _, kind, _ in rows if kind in ("logical", "cold")]
    table = "".join(f'<tr><th scope="row">{escape(name)}</th><td>{escape(when)}</td><td>{escape(kind)}</td>'
                    f"<td>{escape(shown_size(size))}</td></tr>" for name, when, kind, size in rows) \
        or '<tr><td colspan="4">No backups yet.</td></tr>'
    listing = ("<section><h2>Backups</h2><div class=\"table\"><table><caption>Under the runtime's backups folder"
               '</caption><thead><tr>'
               '<th scope="col">Backup</th><th scope="col">Time</th><th scope="col">Kind</th><th scope="col">Size'
               f'</th></tr></thead><tbody>{table}</tbody></table></div><div class="actions">'
               + form("backup", '<input type="hidden" name="kind" value="logical">', "Back up now (logical)")
               + form("backup", '<input type="hidden" name="kind" value="cold">', "Back up now (cold)", look=quiet)
               + "</div></section>")
    restored = last_restore(install)
    restore = ("<section><h2>Restore</h2><p>A restore replaces the current data; you see what first, and the current "
               "data is backed up before anything is replaced.</p>"
               + (f'<p><a href="/backups/restore/{escape(restored)}">The last restore</a>: its result, and the release '
                  "of tasks other worker ids still hold.</p>" if restored else "")
               + (form("restore", pages.select("source", "From a backup here", restorable, "",
                                               error=errors.get("source")), "Review the restore")
                  if restorable else "<p>No logical or cold backup here yet.</p>")
               + form("upload", pages.select("kind", "Uploaded backup", [
                   ("folder", "a backup folder, zipped (manifest.json with engine.zip, engine-pg0/ or auth-data/)"),
                   ("engine-zip", "an engine.zip from hindsight-admin backup")], "folder", error=errors.get("kind"),
                                    hint="Zip a backup folder with `zip -r` on Linux: it keeps the files' modes, "
                                         "which a cold backup needs.")
                      + pages.file_field("archive", "The .zip file", error=errors.get("archive"), accept=".zip"),
                      "Upload and review the restore", multipart=True) + "</section>")
    names = [(n, n) for n in snapshots(install)]
    snaps = ("<section><h2>Snapshots</h2><p>A snapshot records every bank's settings and counts; comparing two lists "
             "each difference, or says they are identical.</p>" + form("snapshot", "", "Take a snapshot now", look=quiet)
             + (form("compare", pages.select("baseline", "Baseline", names, names[-1][0], error=errors.get("baseline"))
                     + pages.select("candidate", "Candidate", names, names[0][0], error=errors.get("candidate")),
                     "Compare") if len(names) >= 2 else "<p>Two snapshots are needed to compare.</p>")
             + "</section>")
    state = install.state()
    settings = install.settings()
    target = settings.get("SYNEDARA_ENGINE_IMAGE_OVERRIDE") or settings.get("SYNEDARA_ENGINE_IMAGE_PIN", "")
    current = state.get("engine_image") or "(not recorded)"
    upgrade = (f"<section><h2>Upgrade</h2><p>The engine runs <code>{escape(current)}</code>; this checkout pins "
               f"<code>{escape(target)}</code>.</p>")
    upgrade += ("<p>As recorded, it already runs the pinned release; an upgrade checks the running engine and says "
                "so.</p>" if current == target else "") + form("upgrade", "", "Review the upgrade", look=quiet)
    try:
        last = json.loads((install.runtime / "last-upgrade.json").read_text())
    except (OSError, ValueError):
        last = None
    if last:
        upgrade += (f"<p>Last upgrade ({escape(last.get('time', '?'))}, {escape(last.get('from', '?'))} to "
                    f"{escape(last.get('to', '?'))}): <strong>{escape(last.get('outcome', '?'))}</strong>"
                    + (f": {escape(last['error'])}" if last.get("error") else "") + ".</p>")
        if last.get("counts"):
            upgrade += ("<p>Counts differed (an upgrade never passes with these):</p><ul>"
                        + "".join(f"<li>{escape(line)}</li>" for line in last["counts"]) + "</ul>")
        if last.get("shape") and last.get("outcome") != "upgraded":
            boxes = "".join(pages.checkbox(shape_key(line), line) for line in last["shape"])
            upgrade += ("<p>Settings changed shape. Tick each line to accept; an upgrade with an unticked line fails "
                        "and is rolled back, as on the command line.</p>"
                        + form("upgrade-accept", boxes, "Upgrade again, accepting the ticked lines"))
    upgrade += "</section>"
    return pages.layout("Backups", listing + restore + snaps + upgrade, user=user, csrf=csrf, errors=errors,
                        current="/backups")


def backup(install, user):
    return jobs.start(install, {"command": ["backup"], "options": {}}, user=user)


def confirm_cold(user, csrf):
    return pages.confirm_page(user, csrf, "Back up cold?",
                              ["The stack stops briefly while its data is copied at rest, then starts again.",
                               "The Synedara Console keeps running."],
                              {"command": ["backup"], "options": {"cold": True}}, [])


def listed_source(install, name):
    """A restorable backup folder by a name the list shows (logical or cold), or None: never another path."""
    if name not in {n for n, _, kind, _ in backups(install) if kind in ("logical", "cold")}:
        return None
    folder = install.runtime / "backups" / name
    return folder if folder.is_dir() and any((folder / part).exists() for part in RESTORE_PARTS) else None


def describe(source):
    """The lines of what a restore of `source` replaces."""
    try:
        manifest = json.loads((source / "manifest.json").read_text())
    except (OSError, ValueError):
        manifest = {}
    parts = [part for part in RESTORE_PARTS if (source / part).exists()]
    lines = [f"Backup: {manifest.get('created', source.name)}, {manifest.get('method', 'uploaded')}; parts: "
             + ", ".join(parts)]
    if manifest.get("engine_image"):
        lines.append(f"Taken from engine image {manifest['engine_image']}")
    if "engine.zip" in parts or "engine-pg0" in parts:
        lines.append("It REPLACES every bank's data (documents, memories, knowledge pages, settings).")
    if "auth-data" in parts:
        lines.append("It REPLACES the sign-in service's data (the realm, its users and clients).")
    lines.append("The current data is saved first (a backup), so this can be undone.")
    return lines


def restore_page(user, csrf, install, source, field):
    banks = "".join(f"<tr><th scope=\"row\">{escape(b)}</th><td>{escape(str(d))}</td><td>{escape(str(m))}</td></tr>"
                    for b, d, m in current_banks(install))
    body = ("<section><h2>What will be replaced</h2><ul>"
            + "".join(f"<li>{escape(line)}</li>" for line in describe(source))
            + "</ul><div class=\"table\"><table><caption>The current banks (replaced)</caption><thead><tr>"
            '<th scope="col">Bank</th>'
            f'<th scope="col">Documents</th><th scope="col">Memories</th></tr></thead><tbody>{banks}</tbody></table></div>'
            f'<div class="actions"><form method="post" action="/backups/restore/apply">{pages.hidden(csrf)}'
            f'<input type="hidden" name="{escape(field[0])}" value="{escape(field[1])}">'
            '<button type="submit" class="danger solid">Restore: replace the current data</button></form>'
            '<a class="button secondary" href="/backups">Cancel</a></div></section>')
    return pages.layout("Review the restore", body, user=user, csrf=csrf, current="/backups")


def start_restore(install, user, source, cleanup=()):
    job_id = jobs.start(install, {"command": ["restore"], "options": {"source": str(source)},
                                  "confirm": ["restore"]}, user=user, cleanup=list(cleanup))
    write_text_atomic(auth.folder(install) / "last-restore", job_id + "\n", 0o600)
    return job_id


def restore_status(user, csrf, install, job_id):
    job = jobs.status(install, job_id)
    if job is None or job.get("command") != ["restore"]:
        return 404, pages.message_page("Not found", "There is no such restore.", user=user, csrf=csrf)
    result = job.get("result") or {}
    body = (f'<p>Restore: {pages.badge(job["status"], pages.TONES.get(job["status"], "bad"))} <a href="/jobs/{escape(job_id)}">Its job</a> '
            "shows its progress.</p>" + ("<p>Reload this page for the result once it has finished.</p>"
                                         if job["status"] == "running" else ""))
    if result.get("error"):
        body += f'<p class="error">{escape(result["error"])}</p>'
    owed = [c for c in result.get("confirmations") or [] if c.get("key") == "release-workers" and not c.get("confirmed")]
    if owed:
        listing = [e["text"].strip() for e in job.get("events") or []
                   if "claimed by other worker ids" in (e.get("text") or "")]
        body += ("<section><h2>Tasks held by other worker ids</h2><p>" + escape(" ".join(listing)) + "</p><p>"
                 + escape(owed[0].get("question", "")) + "</p>"
                 f'<form method="post" action="/backups/release">{pages.hidden(csrf)}<button type="submit">Release '
                 "them for this engine to run</button></form></section>")
    elif job["status"] == "ok":
        body += "<p>Restored; no task was held by another worker id.</p>"
    return 200, pages.layout("Restore", body, user=user, csrf=csrf, current="/backups")


def release(install, user):
    return jobs.start(install, {"command": ["release-workers"], "options": {}, "confirm": ["release-workers"]},
                      user=user)


def sweep_uploads(install):
    cutoff = time.time() - UPLOAD_HOURS * 3600
    for folder in (install.runtime / "console").glob("restore-*"):
        try:
            if folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def take_upload(install, kind, archive):
    """The uploaded backup, made a restore source under console/restore-<id>/backup; returns its id. Refused
    before anything is kept: not a zip, a member outside the folder or a link, more than the free space."""
    sweep_uploads(install)
    if kind not in ("folder", "engine-zip"):
        raise SynedaraError("kind: choose what the upload is")
    if archive is None or not zipfile.is_zipfile(archive.path):
        raise SynedaraError("not a .zip file")
    upload_id = secrets.token_hex(16)
    folder = auth.folder(install) / f"restore-{upload_id}"
    folder.mkdir(mode=0o700)
    try:
        source = folder / "backup"
        source.mkdir(mode=0o700)
        if kind == "engine-zip":
            os.replace(archive.path, source / "engine.zip")  # the same file system: moved, never copied
            os.chmod(source / "engine.zip", 0o600)
        else:
            extract(archive.path, source, shutil.disk_usage(install.runtime).free)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return upload_id


def extract(archive, target, free):
    """Unpack into `target` (its folder 0700 keeps it private): each file keeps its owner permission bits from the
    zip (a cold backup holds programs), never setuid, setgid or sticky. What the zip format or the disk refuses is
    said, never a broken page."""
    try:
        unpack(archive, target, free)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, OSError) as e:
        raise SynedaraError(f"the zip cannot be unpacked: {e}")


def unpack(archive, target, free):
    with zipfile.ZipFile(archive) as z:
        members = [m for m in z.infolist() if not Path(m.filename).parts or Path(m.filename).parts[0] not in IGNORED
                   and Path(m.filename).name not in IGNORED]
        if len(members) > MAX_ENTRIES:
            raise SynedaraError(f"the zip holds more than {MAX_ENTRIES} entries")
        names = [m.filename for m in members]
        if any(n.startswith("/") or ".." in Path(n).parts or Path(n).is_absolute() for n in names):
            raise SynedaraError("a file in the zip would land outside the backup folder")
        if any(stat.S_ISLNK(m.external_attr >> 16) for m in members):
            raise SynedaraError("the zip holds a link; a backup holds files and folders only")
        if sum(m.file_size for m in members) > free - 256 * 1024 ** 2:
            raise SynedaraError("there is not enough free disk space to unpack it")
        tops = {Path(n).parts[0] for n in names if Path(n).parts}
        strip = len(tops) == 1 and not any(Path(n).parts[0] in RESTORE_PARTS for n in names)
        for member in members:
            parts = Path(member.filename).parts[1 if strip else 0:]
            if not parts:
                continue
            dest = target.joinpath(*parts)
            if member.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            mode = (member.external_attr >> 16) & 0o777  # 0 when the zip was made where there are no such bits
            os.chmod(dest, mode or 0o644)
    if not any((target / part).exists() for part in RESTORE_PARTS):
        raise SynedaraError("no engine.zip, engine-pg0/ or auth-data/ in it: not a backup folder")


def claim_upload(install, upload_id):
    """The upload for its restore job, moved out of the sweep's reach by an atomic rename; None when it is gone
    or already claimed. The job's cleanup deletes it once it has ended."""
    source = uploaded_source(install, upload_id)
    if source is None:
        return None
    claimed = source.parent.with_name(f"restoring-{upload_id}")
    try:
        os.rename(source.parent, claimed)
    except OSError:
        return None
    return claimed / "backup"


def uploaded_source(install, upload_id):
    if not UPLOAD.match(upload_id or ""):
        return None
    source = install.runtime / "console" / f"restore-{upload_id}" / "backup"
    return source if source.is_dir() else None


def take_snapshot(install, user):
    folder = install.runtime / "backups" / "snapshots"
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    name = datetime.now().strftime("%Y-%m-%dT%H-%M-%S") + ".json"
    return jobs.start(install, {"command": ["snapshot"], "options": {"action": "take", "paths": [str(folder / name)]}},
                      user=user)


def compare(install, user, form):
    """(job id, errors)."""
    known = set(snapshots(install))
    errors = {f: "choose a listed snapshot" for f in ("baseline", "candidate")
              if form.get(f) not in known or not SNAPSHOT.match(form.get(f, ""))}
    if errors:
        return None, errors
    folder = install.runtime / "backups" / "snapshots"
    return jobs.start(install, {"command": ["snapshot"], "options": {
        "action": "compare", "paths": [str(folder / form["baseline"]), str(folder / form["candidate"])]}},
        user=user), {}


UPGRADE_STEPS = ["The target image is pulled; a snapshot and a cold backup are taken (the stack stops briefly).",
                 "The engine starts on the target image and migrates its database; snapshots are compared.",
                 "Count differences fail it; shape differences must be accepted line by line.",
                 "Any failure restores the backup on the previous image, automatically.",
                 "Each step is shown on the job's page. The Synedara Console keeps running."]


def confirm_upgrade(user, csrf):
    return pages.confirm_page(user, csrf, "Upgrade the engine?", UPGRADE_STEPS, {"command": ["upgrade"], "options": {}},
                              [])


def ticked_shape(install, form):
    try:
        shape = json.loads((install.runtime / "last-upgrade.json").read_text()).get("shape") or []
    except (OSError, ValueError):
        shape = []
    return [line for line in shape if form.get(shape_key(line)) == "yes"]


def confirm_upgrade_accepting(user, csrf, lines):
    return pages.confirm_page(user, csrf, "Upgrade again?",
                              [f"Accepted: {line}" for line in lines] + UPGRADE_STEPS, {}, [],
                              action="/backups/upgrade-accept/apply", fields={"lines": json.dumps(lines)})


def upgrade_accepting(install, user, form):
    try:
        lines = json.loads(form.get("lines", "[]"))
        if not isinstance(lines, list) or not all(isinstance(line, str) and "\n" not in line for line in lines):
            raise ValueError("expected a list of lines")
    except ValueError as e:
        raise SynedaraError(f"the accepted lines cannot be read: {e}")
    source = auth.folder(install) / f"upgrade-accept-{secrets.token_hex(16)}.txt"
    write_text_atomic(source, "".join(line + "\n" for line in lines), 0o600)
    return jobs.start(install, {"command": ["upgrade"], "options": {"accept_diff": str(source)}}, user=user,
                      cleanup=[source])
