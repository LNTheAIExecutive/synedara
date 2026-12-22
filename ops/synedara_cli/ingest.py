"""`synedara ingest <bank> <manifest.json> [--verify]` (guide Phase 6.8): canonical documents kept in memory
under stable ids, replaced in place when they change.

The manifest is a JSON list of {file, document_id, timestamp?, tags?, context?}, with paths relative to it.
Each document is retained with its document_id and `update_mode: "replace"` (MemoryItem, api/http.py:1290 at
v1.1.0), so a rerun replaces and never duplicates. `--verify` reads each document back
(GET .../documents/{id}, `original_text`, http.py:8221-8255, 2798-2801) and compares it with the file.
"""
import json
from pathlib import Path

from .api import Api
from .util import SynedaraError, info

ENTRY_KEYS = ("file", "document_id", "timestamp", "tags", "context")
TIMEOUT = 3600  # a large document at ai=on is extracted while the request waits


def load_manifest(path):
    """[(entry, text)], every entry and file checked before anything is sent."""
    path = Path(path)
    try:
        entries = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise SynedaraError(f"cannot read manifest {path}: {e}")
    if not isinstance(entries, list) or not entries:
        raise SynedaraError(f"{path}: expected a non-empty JSON list of {{file, document_id, ...}}")
    problems, loaded, ids = [], [], set()
    for i, entry in enumerate(entries):
        where = f"entry {i}"
        if not isinstance(entry, dict):
            problems.append(f"{where}: not an object")
            continue
        problems += [f"{where}: unknown key {k!r} (allowed: {', '.join(ENTRY_KEYS)})" for k in entry if k not in ENTRY_KEYS]
        doc_id, file = entry.get("document_id"), entry.get("file")
        if not isinstance(doc_id, str) or not doc_id.strip():
            problems.append(f"{where}: document_id is required (text)")
        elif doc_id in ids:
            problems.append(f"{where}: document_id {doc_id!r} listed twice")
        else:
            ids.add(doc_id)
            where = f"{doc_id}"
        if "timestamp" in entry and not isinstance(entry["timestamp"], str):
            problems.append(f"{where}: timestamp must be text (ISO 8601, or 'unset')")
        if "context" in entry and not isinstance(entry["context"], str):
            problems.append(f"{where}: context must be text")
        if "tags" in entry and not (isinstance(entry["tags"], list) and all(isinstance(t, str) for t in entry["tags"])):
            problems.append(f"{where}: tags must be a list of text")
        if not isinstance(file, str) or not file:
            problems.append(f"{where}: file is required")
            continue
        if Path(file).is_absolute():
            problems.append(f"{where}: file must be a path relative to the manifest, got {file}")
            continue
        source = (path.parent / file).resolve()
        try:
            text = source.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            problems.append(f"{where}: cannot read {source}: {e}")
            continue
        if not text.strip():
            problems.append(f"{where}: {source} is empty")
            continue
        loaded.append((entry, text))
    if problems:
        raise SynedaraError(f"{path}: nothing was ingested:\n  - " + "\n  - ".join(problems))
    return loaded


def item(entry, text):
    body = {"content": text, "document_id": entry["document_id"], "update_mode": "replace"}
    for key in ("timestamp", "tags", "context"):
        if key in entry:
            body[key] = entry[key]
    return body


def first_difference(a, b):
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i
    return min(len(a), len(b))


def cmd_ingest(install, runner, args):
    bank = args.bank_id
    if bank not in {b["id"] for b in install.banks()}:
        raise SynedaraError(f"bank {bank!r} is not on the list; add it first with `synedara configure --bank {bank}`")
    documents = load_manifest(args.manifest)
    base = Api.for_install(install)
    api = Api(base.base, base.token, timeout=TIMEOUT)
    failed = 0
    for entry, text in documents:
        doc_id = entry["document_id"]
        try:
            api.retain_document(bank, item(entry, text))
        except SynedaraError as e:
            failed += 1
            print(f"FAILED  {doc_id}: {e}", flush=True)
            continue
        if not args.verify:
            print(f"OK      {doc_id} ({len(text)} characters, replaced in place)", flush=True)
            continue
        try:
            stored = (api.get_document(bank, doc_id) or {}).get("original_text")
        except SynedaraError as e:
            failed += 1
            print(f"FAILED  {doc_id}: stored, but reading it back failed: {e}", flush=True)
            continue
        if stored is None:
            failed += 1
            print(f"FAILED  {doc_id}: stored, but cannot be verified: the bank keeps no document text "
                  "(its store_document_text setting is off)", flush=True)
        elif stored != text:
            failed += 1
            print(f"FAILED  {doc_id}: stored text differs from the file (first difference at character "
                  f"{first_difference(stored, text)}; stored {len(stored)}, file {len(text)} characters)", flush=True)
        else:
            print(f"OK      {doc_id} ({len(text)} characters, replaced in place, verified)", flush=True)
    info(f"{len(documents) - failed} of {len(documents)} document(s) ingested into {bank}"
         + (f"; {failed} failed" if failed else ""))
    return 1 if failed else 0
