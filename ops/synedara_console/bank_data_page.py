"""The bank data and documents page (guide Phase 7.6): a listed bank's data exported, imported and repaired,
its configuration exported, and reference documents uploaded and ingested, each as a job of the operations
core with the CLI's rules. Uploads are checked before anything is sent; a download is only a file a finished
job reported, inside the backups folder or the Console's own exports folder.
"""
import json
import os
import secrets
import time
from html import escape
from pathlib import Path

from synedara_cli import ingest
from synedara_cli.api import Api
from synedara_cli.util import SynedaraError, write_text_atomic
from . import auth, jobs, pages
from .banks_page import lan_base

ROWS = 10
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
EXPORTS_KEPT_DAYS = 7
ZIP_SIGNATURE = b"PK\x03\x04"
DOWNLOADABLE = ("bank-archive", "banks-entry-masked")  # never an entry with webhook URLs or header values


def counts(install, bank_id):
    """(documents, memories), or (None, None) when the engine cannot say."""
    try:
        stats = Api.for_install(install).bank_stats(bank_id)
    except SynedaraError:
        return None, None
    return stats.get("total_documents", 0), stats.get("total_nodes", 0)


def holds_data(install, bank_id):
    documents, memories = counts(install, bank_id)
    return bool(documents or memories)


def page(user, csrf, install, bank_id, errors=None, values=None):
    errors, values = errors or {}, values or {}
    path = f"/banks/data/{bank_id}"
    documents, memories = counts(install, bank_id)
    state = ("The engine could not be reached: the counts are unknown." if documents is None else
             f"{documents} documents, {memories} memories.")

    def form(action, button, inner="", multipart=False, look=""):
        kind = ' enctype="multipart/form-data"' if multipart else ""
        return (f'<form method="post" action="{escape(path)}/{action}"{kind} novalidate>{pages.hidden(csrf)}'
                f'{inner}<button type="submit"{look}>{escape(button)}</button></form>')
    quiet = ' class="secondary"'

    export = ("<section><h2>Export data</h2><p>The whole bank (documents, memories, configuration; no embeddings) as the "
              "engine's portable archive. It is kept in the backups folder and offered as a download.</p>"
              + form("export-data", "Export data", look=quiet) + "</section>")
    if documents or memories:
        import_form = (f'<p>{escape(bank_id)} holds data, and the engine imports a whole bank, never into one with '
                       "data. Import under an empty listed bank, or delete this one's data first.</p>")
    else:
        import_form = form("import", "Import", pages.file_field("archive", "Archive (.zip from Export data)",
                                                                 error=errors.get("archive"), accept=".zip")
                           + pages.checkbox("confirm", f"Replace bank {bank_id} with this archive. The bank must be "
                                            "empty; it is saved first.", error=errors.get("confirm")), True)
    importing = ("<section><h2>Import an archive</h2>"
                 + (f'<p class="error" id="import" tabindex="-1">{escape(errors["import"])}</p>'
                    if errors.get("import") else "") + import_form + "</section>")
    repair = ("<section><h2>Repair</h2><p>Rebuilds missing search indexes. Check shows what would be repaired; the result "
              "is the engine's count per kind of index, and the names of any that failed.</p>"
              '<div class="actions">' + form("repair-check", "Check (dry run)", look=quiet)
              + form("repair", "Repair", look=quiet) + "</div></section>")
    config = ("<section><h2>Export configuration</h2><p>A banks-file entry for this bank. Webhook URLs, header and parameter "
              "values are masked and signing secrets are never included: replace the masked values before using "
              "it.</p>" + form("export-config", "Export configuration", look=quiet) + "</section>")
    rows = ""
    for n in range(ROWS):
        rows += (f'<fieldset class="compact"><legend>Document {n + 1}</legend>'
                 + pages.file_field(f"file-{n}", "File (UTF-8 text)", error=errors.get(f"file-{n}"))
                 + pages.field(f"id-{n}", "Id (empty: the file name)", value=values.get(f"id-{n}"),
                               error=errors.get(f"id-{n}"),
                               hint="A document with the same id is replaced in place, never duplicated.")
                 + pages.field(f"timestamp-{n}", "Timestamp (optional, ISO 8601)", value=values.get(f"timestamp-{n}"),
                               error=errors.get(f"timestamp-{n}"))
                 + pages.field(f"tags-{n}", "Tags (optional, comma-separated)", value=values.get(f"tags-{n}"),
                               error=errors.get(f"tags-{n}"))
                 + pages.field(f"context-{n}", "Context (optional)", value=values.get(f"context-{n}"),
                               error=errors.get(f"context-{n}"))
                 + "</fieldset>")
    docs = (f"<section><h2>Documents</h2><p>Reference documents kept in memory under stable ids. Each is a UTF-8 text file "
            f"of at most {MAX_DOCUMENT_BYTES // (1024 * 1024)} MiB. The results are shown per document; one failure "
            f'does not stop the rest. To look at stored documents, use the <a href="{escape(lan_base(install))}'
            f'/banks/{escape(bank_id)}?view=documents">admin UI\'s documents view</a>.</p>'
            + form("documents", "Ingest", rows + pages.checkbox("verify", "Verify: read each document back and compare "
                                                                "it with the upload", checked=bool(values.get("verify"))),
                   True) + "</section>")
    body = (f"<p>{escape(state)} <a href=\"/banks/edit/{escape(bank_id)}\">Configuration of {escape(bank_id)}</a></p>"
            + export + importing + repair + config + docs)
    return pages.layout(f"Data of bank {bank_id}", body, user=user, csrf=csrf, errors=errors, current="/banks")


def export_data(install, user, bank_id):
    return jobs.start(install, {"command": ["bank", "export-data"], "options": {"bank_id": bank_id}}, user=user)


def export_config(install, user, bank_id):
    exports = auth.folder(install) / "exports"
    exports.mkdir(mode=0o700, exist_ok=True)
    prune_exports(install)
    folder = exports / secrets.token_hex(16)
    folder.mkdir(mode=0o700)
    return jobs.start(install, {"command": ["bank", "export"], "options": {
        "bank_ids": [bank_id], "out": str(folder / f"{bank_id}.json"), "masked": True}}, user=user)


def prune_exports(install):
    """Configuration exports older than EXPORTS_KEPT_DAYS, and the folders of exports that wrote nothing."""
    cutoff = time.time() - EXPORTS_KEPT_DAYS * 86400
    for folder in (install.runtime / "console" / "exports").glob("*"):
        try:
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                for old in folder.iterdir():
                    if old.stat().st_mtime < cutoff:
                        old.unlink(missing_ok=True)
                folder.rmdir()
        except OSError:
            continue  # a newer file in it: kept until it is old enough too


def repair_check(install, user, bank_id):
    return jobs.start(install, {"command": ["bank", "repair"], "options": {"bank_id": bank_id, "dry_run": True}},
                      user=user)


def repair_confirm(user, csrf, bank_id):
    return pages.confirm_page(user, csrf, f"Repair the search indexes of {bank_id}?",
                              [f"bank {bank_id}: missing search indexes are rebuilt (the engine's repair-bank)"],
                              {"command": ["bank", "repair"], "options": {"bank_id": bank_id}}, [])


def check_import(install, bank_id, fields, files):
    """(archive path, errors)."""
    errors = {}
    if holds_data(install, bank_id):
        errors["import"] = (f"{bank_id} holds data, and the engine imports a whole bank, never into one with data")
        return None, errors
    archive = (files.get("archive") or [None])[0]
    if archive is None:
        errors["archive"] = "choose the archive"
    else:
        with open(archive.path, "rb") as f:
            if f.read(len(ZIP_SIGNATURE)) != ZIP_SIGNATURE:
                errors["archive"] = "not a .zip archive (from Export data)"
    if fields.get("confirm") != "yes":
        errors["confirm"] = "confirm the import"
    return (archive.path if archive and not errors else None), errors


def start_import(install, user, bank_id, archive, folder):
    return jobs.start(install, {"command": ["bank", "import-data"], "options": {"bank_id": bank_id,
                                                                               "archive": str(archive)},
                                "confirm": ["import-data"]}, user=user, cleanup=[folder])


def check_documents(fields, files):
    """(manifest entries with their upload path, errors), every row checked before anything is sent."""
    entries, errors, ids = [], {}, set()
    for n in range(ROWS):
        upload = (files.get(f"file-{n}") or [None])[0]
        doc_id = fields.get(f"id-{n}", "").strip()
        timestamp, tags = fields.get(f"timestamp-{n}", "").strip(), fields.get(f"tags-{n}", "").strip()
        context = fields.get(f"context-{n}", "").strip()
        if upload is None:
            if doc_id or timestamp or tags or context:
                errors[f"file-{n}"] = "choose a file for this document"
            continue
        if upload.size > MAX_DOCUMENT_BYTES:
            errors[f"file-{n}"] = f"{upload.filename}: larger than {MAX_DOCUMENT_BYTES} bytes"
            continue
        try:
            text = upload.path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            errors[f"file-{n}"] = f"{upload.filename}: not UTF-8 text"
            continue
        if not text.strip():
            errors[f"file-{n}"] = f"{upload.filename}: empty"
            continue
        doc_id = doc_id or upload.filename.strip()
        if not doc_id:
            errors[f"id-{n}"] = "give the document an id"
            continue
        if doc_id in ids:
            errors[f"id-{n}"] = f"{doc_id}: listed twice"
            continue
        ids.add(doc_id)
        entry = {"file": upload.path.name, "document_id": doc_id}
        if timestamp:
            entry["timestamp"] = timestamp
        if tags:
            entry["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
        if context:
            entry["context"] = context
        entries.append(entry)
    if not entries and not errors:
        errors["file-0"] = "choose at least one document"
    return entries, errors


def start_documents(install, user, bank_id, entries, folder, verify):
    manifest = Path(folder) / "manifest.json"
    write_text_atomic(manifest, json.dumps(entries, indent=2, ensure_ascii=False) + "\n", 0o600)
    ingest.load_manifest(manifest)  # the CLI's own checks, before the job starts
    return jobs.start(install, {"command": ["ingest"], "options": {"bank_id": bank_id, "manifest": str(manifest),
                                                                   "verify": verify}}, user=user, cleanup=[folder])


def downloadable(install, job, n):
    """The path of the n-th file a finished, successful job reported, when it lies inside the backups folder or the
    Console's exports folder and still exists; else None."""
    result = (job or {}).get("result") or {}
    if (job or {}).get("status") != "ok" or not (n.isascii() and n.isdigit()):
        return None
    files = result.get("files") or []
    entry = files[int(n)] if int(n) < len(files) else None
    if not isinstance(entry, dict) or entry.get("kind") not in DOWNLOADABLE or not isinstance(entry.get("path"), str):
        return None
    path = Path(entry["path"]).resolve()
    allowed = [(install.runtime / "backups").resolve(), (install.runtime / "console" / "exports").resolve()]
    if not any(folder in path.parents for folder in allowed) or not path.is_file():
        return None
    return path


def downloads(install, job):
    """[(n, file name)] the job page links."""
    files = ((job or {}).get("result") or {}).get("files") or []
    return [(str(n), downloadable(install, job, str(n)).name) for n in range(len(files))
            if downloadable(install, job, str(n))]


def upload_folder(install):
    folder = auth.folder(install) / f"uploads-{secrets.token_hex(16)}"
    folder.mkdir(mode=0o700)
    os.chmod(folder, 0o700)
    return folder
