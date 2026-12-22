"""Engine REST client (standard library), reached through the gateway's LAN listener."""
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request

from .util import SynedaraError

TIMEOUT = 60


class Api:
    def __init__(self, base_url, token, timeout=TIMEOUT):
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        # Never through a proxy: the engine is on this host.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def for_install(cls, install, settings=None, secrets=None):
        settings = settings or install.settings()
        secrets = secrets or install.secrets()
        from .settings import local_api_url
        return cls(local_api_url(settings), secrets["SYNEDARA_TENANT_API_KEY"])

    def request(self, method, path, body=None, auth=True, ok=(200, 201, 202, 204)):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            with e:
                try:
                    detail = e.read().decode(errors="replace")[:500]
                except (http.client.HTTPException, OSError):
                    detail = "(the error body could not be read)"
            if e.code in ok:
                return e.code, detail
            raise SynedaraError(f"{method} {path} returned HTTP {e.code}: {detail}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as e:
            raise SynedaraError(f"{method} {path} failed: {getattr(e, 'reason', e)}")
        if status not in ok:
            raise SynedaraError(f"{method} {path} returned HTTP {status}")
        try:
            return status, (json.loads(raw) if raw.strip() else None)
        except ValueError:
            raise SynedaraError(f"{method} {path} returned HTTP {status} with a body that is not JSON: "
                                f"{raw[:80].decode(errors='replace')!r}")

    def get(self, path, **kw):
        return self.request("GET", path, **kw)[1]

    # --- engine operations used by the CLI ---------------------------------------------
    def health(self):
        return self.get("/health", auth=False)

    def version(self):
        return self.get("/version", auth=False)

    def list_banks(self):
        banks, offset = [], 0
        while True:
            page = self.get(f"/v1/default/banks?limit=100&offset={offset}")
            batch = page.get("banks", [])
            banks.extend(batch)
            total = page.get("total")
            if total is None or not batch or len(banks) >= total:
                return banks
            offset += len(batch)

    def bank_name(self, bank_id):
        """A bank's display name, None when there is no such bank. The manifest carries none; the list filters
        on id or name (q, api/http.py:5992-6007 at v1.3.0), so the exact id is picked out of the matches."""
        banks, offset = [], 0
        while True:
            page = self.get(f"/v1/default/banks?q={_q(bank_id)}&limit=100&offset={offset}")
            batch = page.get("banks", [])
            banks.extend(batch)
            total = page.get("total")
            if total is None or not batch or len(banks) >= total:
                break
            offset += len(batch)
        return next((b.get("name") for b in banks if b.get("bank_id") == bank_id), None)

    def set_bank_name(self, bank_id, name):
        """PATCH sets only the fields given, on an existing bank (api/http.py:8317-8360 at v1.3.0)."""
        return self.request("PATCH", f"/v1/default/banks/{_q(bank_id)}", {"name": name})[1]

    # Bank template manifest (api/http.py:8976-9153, 9717 at v1.1.0). The import writes the
    # mission to the reflect_mission config, as a REST PUT does (docs/bugs.md B9).
    def bank_template_schema(self):
        return self.get("/v1/bank-template-schema")

    def export_bank(self, bank_id):
        """The bank's manifest, or None when the bank does not exist."""
        status, body = self.request("GET", f"/v1/default/banks/{_q(bank_id)}/export", ok=(200, 404))
        return None if status == 404 else body

    def import_bank(self, bank_id, manifest, dry_run=False):
        """Creates a missing bank; dry_run validates only and creates nothing."""
        query = "?dry_run=true" if dry_run else ""
        return self.request("POST", f"/v1/default/banks/{_q(bank_id)}/import{query}", manifest)[1]

    # Webhooks (api/http.py:10035-10270 at v1.1.0)
    def list_webhooks(self, bank_id):
        hooks, offset = [], 0
        while True:
            page = self.get(f"/v1/default/banks/{_q(bank_id)}/webhooks?limit=1000&offset={offset}")
            batch = page.get("items", [])
            hooks.extend(batch)
            if not batch or len(hooks) >= page.get("total", 0):
                return hooks
            offset += len(batch)

    def create_webhook(self, bank_id, body):
        return self.request("POST", f"/v1/default/banks/{_q(bank_id)}/webhooks", body)[1]

    def update_webhook(self, bank_id, webhook_id, fields):
        return self.request("PATCH", f"/v1/default/banks/{_q(bank_id)}/webhooks/{_q(webhook_id)}", fields)[1]

    def reset_bank_config(self, bank_id):
        """Removes every per-bank setting override (api/http.py:9944-9969 at v1.1.0); the engine's defaults apply."""
        return self.request("DELETE", f"/v1/default/banks/{_q(bank_id)}/config")[1]

    def delete_webhook(self, bank_id, webhook_id):
        return self.request("DELETE", f"/v1/default/banks/{_q(bank_id)}/webhooks/{_q(webhook_id)}")[1]

    # Directives and mental models by id (api/http.py:7819-7999, 7462 at v1.1.0); the banks file names
    # directives by name, so a directive's id is looked up in the listing (inactive ones included).
    def list_directives(self, bank_id):
        items, offset = [], 0
        while True:
            page = self.get(f"/v1/default/banks/{_q(bank_id)}/directives?active_only=false&limit=1000&offset={offset}")
            batch = page.get("items", [])
            items.extend(batch)
            if not batch or len(items) >= page.get("total", 0):
                return items
            offset += len(batch)

    def delete_directive(self, bank_id, directive_id):
        return self.request("DELETE", f"/v1/default/banks/{_q(bank_id)}/directives/{_q(directive_id)}")[1]

    def delete_mental_model(self, bank_id, model_id):
        return self.request("DELETE", f"/v1/default/banks/{_q(bank_id)}/mental-models/{_q(model_id)}")[1]

    def retain(self, bank_id, content, document_id):
        return self.request("POST", f"/v1/default/banks/{_q(bank_id)}/memories",
                            {"items": [{"content": content, "document_id": document_id}], "async": False})[1]

    def recall(self, bank_id, query):
        return self.request("POST", f"/v1/default/banks/{_q(bank_id)}/memories/recall", {"query": query})[1]

    def retain_document(self, bank_id, item):
        """One document, synchronously (ingest: document_id with update_mode replace)."""
        return self.request("POST", f"/v1/default/banks/{_q(bank_id)}/memories", {"items": [item], "async": False})[1]

    def get_document(self, bank_id, document_id):
        return self.get(f"/v1/default/banks/{_q(bank_id)}/documents/{_q(document_id)}")

    def delete_document(self, bank_id, document_id):
        return self.request("DELETE", f"/v1/default/banks/{_q(bank_id)}/documents/{_q(document_id)}")[1]

    def delete_document_if_present(self, bank_id, document_id):
        """True when the document was deleted, False when the bank has no such document (HTTP 404)."""
        status, _ = self.request("DELETE", f"/v1/default/banks/{_q(bank_id)}/documents/{_q(document_id)}",
                                 ok=(200, 202, 204, 404))
        return status != 404

    def reflect(self, bank_id, query):
        return self.request("POST", f"/v1/default/banks/{_q(bank_id)}/reflect", {"query": query})[1]

    def list_pages(self, bank_id):
        """Knowledge pages with their trigger (detail=content: the default listing omits it)."""
        pages, offset = [], 0
        while True:
            page = self.get(f"/v1/default/banks/{_q(bank_id)}/mental-models?detail=content&limit=100&offset={offset}")
            batch = page.get("items", [])
            pages.extend(batch)
            if not batch or len(pages) >= page.get("total", 0):
                return pages
            offset += len(batch)

    def update_page_trigger(self, bank_id, page_id, trigger):
        return self.request("PATCH", f"/v1/default/banks/{_q(bank_id)}/mental-models/{_q(page_id)}",
                            {"trigger": trigger})[1]

    def delete_bank(self, bank_id):
        return self.request("DELETE", f"/v1/default/banks/{_q(bank_id)}")[1]

    def bank_stats(self, bank_id):
        return self.get(f"/v1/default/banks/{_q(bank_id)}/stats")


def _q(segment):
    return urllib.parse.quote(segment, safe="")
