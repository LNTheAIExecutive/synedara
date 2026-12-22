#!/usr/bin/env python3
"""Snapshot a Hindsight instance's bank settings and data counts.

Used to prove that a migrated instance is identical to its source before and
after the data transfer. Two sections per bank:

  settings  must be identical between instances: bank config, directives
            (active and inactive), webhooks, knowledge-page definitions (id, name,
            source query, tags, max_tokens, trigger) and the knowledge-base tree.
  counts    must match at cutover, and only grow afterwards: memories, links,
            documents, observations, tags, pages, operations by status.

Fields that change on their own (page content, refresh timestamps, staleness,
reflect output) are deliberately excluded from settings.

Usage:
  HINDSIGHT_API_URL=http://<engine-host>:<port> \
  HINDSIGHT_SECRETS_FILE=/path/to/secrets.env \
  snapshot.py take OUT.json

  snapshot.py compare BASELINE.json CANDIDATE.json

`compare` exits 1 on any settings difference or count mismatch.
"""
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

TIMEOUT_SECONDS = 60
PAGE_LIMIT = 500

PAGE_SETTING_FIELDS = ("id", "name", "source_query", "tags", "max_tokens", "trigger", "created_at")
TREE_VOLATILE_FIELDS = ("timestamp", "is_stale")
STATS_COUNT_FIELDS = (
    "total_nodes",
    "total_links",
    "total_documents",
    "total_observations",
    "nodes_by_fact_type",
    "links_by_link_type",
    "operations_by_status",
    "pending_operations",
    "failed_operations",
    "pending_consolidation",
    "failed_consolidation",
)


def fail(message):
    print(f"ERROR: {message}", file=sys.stderr)
    sys.exit(2)


def read_token(secrets_file):
    try:
        with open(secrets_file) as f:
            for line in f:
                if line.startswith("HINDSIGHT_API_TENANT_API_KEY="):
                    return line.split("=", 1)[1].strip()
    except OSError as e:
        fail(f"cannot read secrets file {secrets_file}: {e}")
    fail(f"HINDSIGHT_API_TENANT_API_KEY not found in {secrets_file}")


class Api:
    def __init__(self, base_url, token):
        self.base = base_url.rstrip("/") + "/v1/default/banks"
        self.token = token

    def get(self, path):
        url = self.base + path
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.token})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            fail(f"GET {url} returned HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError) as e:
            fail(f"GET {url} failed: {e}")

    def get_all(self, path):
        """Page through an endpoint that returns {items, total}."""
        items, offset = [], 0
        sep = "&" if "?" in path else "?"
        while True:
            page = self.get(f"{path}{sep}limit={PAGE_LIMIT}&offset={offset}")
            batch = page.get("items", [])
            items.extend(batch)
            total = page.get("total")
            if total is None or not batch or len(items) >= total:
                return items
            offset += len(batch)


def strip_tree(nodes):
    out = []
    for node in nodes:
        kept = {k: v for k, v in node.items() if k not in TREE_VOLATILE_FIELDS and k != "children"}
        kept["children"] = strip_tree(node.get("children", []))
        out.append(kept)
    return out


def snapshot_bank(api, bank):
    pages = api.get_all(f"/{bank}/mental-models?detail=content")
    stats = api.get(f"/{bank}/stats")
    tags = api.get_all(f"/{bank}/tags")
    settings = {
        "config": api.get(f"/{bank}/config"),
        "directives": sorted(api.get_all(f"/{bank}/directives?active_only=false"), key=lambda d: d.get("id", "")),
        "webhooks": sorted(api.get(f"/{bank}/webhooks").get("items", []), key=lambda w: w.get("id", "")),
        "pages": sorted(
            ({k: p.get(k) for k in PAGE_SETTING_FIELDS} for p in pages), key=lambda p: p["id"]
        ),
        "knowledge_tree": strip_tree(api.get(f"/{bank}/knowledge-base/tree").get("roots", [])),
    }
    counts = {k: stats.get(k) for k in STATS_COUNT_FIELDS}
    counts["pages"] = len(pages)
    counts["tags"] = {t["tag"]: t["count"] for t in tags}
    return settings, counts


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def take(out_path):
    base_url = os.environ.get("HINDSIGHT_API_URL") or fail("HINDSIGHT_API_URL is not set")
    secrets_file = os.environ.get("HINDSIGHT_SECRETS_FILE") or fail("HINDSIGHT_SECRETS_FILE is not set")
    api = Api(base_url, read_token(secrets_file))
    listing = api.get("")
    if "banks" not in listing:
        fail(f"unexpected bank listing shape: keys {sorted(listing)}")
    bank_ids = sorted(b["bank_id"] for b in listing["banks"])
    if listing.get("total") is not None and listing["total"] != len(bank_ids):
        fail(f"bank listing is paginated: got {len(bank_ids)} of {listing['total']} banks")
    result = {"banks": bank_ids, "settings": {}, "settings_sha256": {}, "counts": {}}
    for bank in bank_ids:
        settings, counts = snapshot_bank(api, bank)
        result["settings"][bank] = settings
        result["settings_sha256"][bank] = digest(settings)
        result["counts"][bank] = counts
    with open(out_path, "w") as f:
        json.dump(result, f, indent=2, sort_keys=True)
    for bank in bank_ids:
        c = result["counts"][bank]
        print(
            f"{bank:10} settings={result['settings_sha256'][bank][:12]} nodes={c['total_nodes']} "
            f"docs={c['total_documents']} obs={c['total_observations']} pages={c['pages']} "
            f"pending_ops={c['pending_operations']}"
        )
    print(f"written: {out_path}")


def compare(baseline_path, candidate_path):
    try:
        with open(baseline_path) as f:
            base = json.load(f)
        with open(candidate_path) as f:
            cand = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        fail(f"cannot load snapshots: {e}")
    problems = []
    if base["banks"] != cand["banks"]:
        problems.append(f"bank list differs: {base['banks']} vs {cand['banks']}")
    for bank in base["banks"]:
        if bank not in cand["settings"]:
            continue
        for section, value in base["settings"][bank].items():
            if cand["settings"][bank].get(section) != value:
                problems.append(f"{bank}: settings.{section} differs")
        for key, value in base["counts"][bank].items():
            if cand["counts"][bank].get(key) != value:
                problems.append(f"{bank}: counts.{key} {value!r} -> {cand['counts'][bank].get(key)!r}")
    print("\n".join(problems) if problems else "IDENTICAL: bank list, all settings and all counts match")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "take":
        take(sys.argv[2])
    elif len(sys.argv) == 4 and sys.argv[1] == "compare":
        compare(sys.argv[2], sys.argv[3])
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
