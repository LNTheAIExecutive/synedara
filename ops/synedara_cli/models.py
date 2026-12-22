"""The models a credential can use, asked from the LLM provider itself (guide Phase 7.4).

Hindsight has no model listing across providers (one default model per provider, config.py's defaults table), so
the Console asks the provider's own listing endpoint, from the server (never from the browser), with a timeout.
The credential travels only in the request header; it is never logged or returned. Endpoints per kind:

  openai      GET {base}/models, Authorization: Bearer <key> (OpenAI and the APIs compatible with it;
              OpenRouter's {base}/models/user: the models this key may use)
  anthropic   GET {base}/models?limit=1000, x-api-key and anthropic-version, paged by after_id
  gemini      GET {base}/models?pageSize=1000, x-goog-api-key, paged by pageToken; only generateContent models
  ollama      GET {base}/api/tags (no credential)

A provider without a listing (or one the Console does not list) keeps a free-text model field.
"""
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from .util import SynedaraError

TIMEOUT = 15
DEADLINE = 30  # one fetch, every page included
MAX_BYTES = 20 * 1024 * 1024  # one answer
MAX_PAGES = 20
ANTHROPIC_VERSION = "2023-06-01"

# provider -> (kind, default base URL or None when the operator gives it, documentation URL[, listing path])
LISTINGS = {
    "openai": ("openai", "https://api.openai.com/v1",
               "https://developers.openai.com/api/reference/resources/models/methods/list"),
    "openai-responses": ("openai", "https://api.openai.com/v1",
                         "https://developers.openai.com/api/reference/resources/models/methods/list"),
    "anthropic": ("anthropic", "https://api.anthropic.com/v1", "https://platform.claude.com/docs/en/api/models-list"),
    "gemini": ("gemini", "https://generativelanguage.googleapis.com/v1beta",
               "https://aistudio.google.com/api-reference/models/list-models"),
    "openrouter": ("openai", "https://openrouter.ai/api/v1",
                   "https://openrouter.ai/docs/api-reference/list-available-models", "/models/user"),
    "requesty": ("openai", "https://router.requesty.ai/v1", "https://docs.requesty.ai/api-reference/endpoint/models-list"),
    "groq": ("openai", "https://api.groq.com/openai/v1", "https://console.groq.com/docs/models"),
    "deepseek": ("openai", "https://api.deepseek.com", "https://api-docs.deepseek.com/api/list-models"),
    "litellm": ("openai", None, "https://docs.litellm.ai/docs/proxy/model_access"),
    "ollama": ("ollama", None, "https://github.com/ollama/ollama/blob/main/docs/api.md#list-local-models"),
    "lmstudio": ("openai", None, "https://lmstudio.ai/docs/app/api/endpoints/openai"),
}
V1_LOCAL = ("lmstudio",)  # a bare host gets /v1, as the engine does (openai_compatible_llm.py:113-130 at v1.3.0)


def listing(provider):
    """(kind, default base URL, docs URL) for a provider with a listing, else None."""
    return LISTINGS.get(provider)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is never followed: the credential header would go along to wherever it points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SynedaraError(f"the provider answered with a redirect (HTTP {code}) to {_shown(newurl)}; enter that "
                            "address as the base URL")


def _get(url, headers, deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise SynedaraError(f"the provider did not finish listing its models within {DEADLINE} s")
    request = urllib.request.Request(url, headers={"Accept": "application/json", **headers})
    opener = urllib.request.build_opener(_NoRedirect)  # the system's proxy settings apply, as for any outbound call
    try:
        with opener.open(request, timeout=min(TIMEOUT, left)) as response:
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise SynedaraError(f"the provider's answer at {_shown(url)} is larger than {MAX_BYTES} bytes")
            return json.loads(body or b"null")
    except urllib.error.HTTPError as e:
        with e:
            status = e.code
        if status in (401, 403):
            raise SynedaraError(f"the provider refused the credential (HTTP {status}); check the key")
        raise SynedaraError(f"the provider answered HTTP {status} at {_shown(url)}")
    except http.client.InvalidURL:
        raise SynedaraError(f"{_shown(url)} is not a valid address")
    except http.client.HTTPException as e:
        raise SynedaraError(f"no valid HTTP answer at {_shown(url)} ({type(e).__name__}); is it the provider's "
                            "address?")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        if deadline - time.monotonic() <= 0:
            raise SynedaraError(f"the provider did not finish listing its models within {DEADLINE} s")
        raise SynedaraError(f"the provider could not be reached at {_shown(url)} ({getattr(e, 'reason', e)}); "
                            f"no answer within {TIMEOUT} s or no connection")
    except ValueError:
        raise SynedaraError(f"the provider's answer at {_shown(url)} is not JSON")


def _shown(url):
    """A URL as shown in an error: scheme, host, port and path, never a login or a query (a key may travel there)."""
    parts = urllib.parse.urlsplit(url)
    try:
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        port = ""
    host = f"[{parts.hostname}]" if parts.hostname and ":" in parts.hostname else (parts.hostname or "")
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _join(base, path, query=None):
    url = base.rstrip("/") + path
    return url + ("?" + urllib.parse.urlencode(query) if query else "")


def fetch(provider, key="", base_url=""):
    """[{"id", "name"}] sorted by id: the models this credential can use at this provider. Raises SynedaraError
    with a message for the operator (no credential in it)."""
    found = listing(provider)
    if found is None:
        raise SynedaraError(f"{provider} has no model listing the Console can ask; type the model")
    kind, default_base = found[0], found[1]
    path = found[3] if len(found) > 3 else "/models"
    base = base_url or default_base
    if not base:
        raise SynedaraError(f"{provider} needs its base URL (where the model server answers) to list its models")
    parts = urllib.parse.urlsplit(base)
    if parts.username or parts.password or parts.query:
        raise SynedaraError("the base URL holds a login or a query; enter it without them")
    base = base.rstrip("/")
    if provider in V1_LOCAL and not urllib.parse.urlsplit(base).path.strip("/"):
        base += "/v1"
    if kind == "anthropic" and base_url:  # the Anthropic SDK's base excludes /v1 (anthropic_llm.py:265-266)
        base += "/v1"
    deadline = time.monotonic() + DEADLINE
    models = []
    if kind == "openai":
        body = _get(_join(base, path), {"Authorization": f"Bearer {key}"} if key else {}, deadline)
        models = [{"id": m["id"], "name": m.get("name") or ""} for m in (body or {}).get("data", [])
                  if isinstance(m, dict) and isinstance(m.get("id"), str)]
    elif kind == "anthropic":
        after = None
        for _ in range(MAX_PAGES):
            body = _get(_join(base, "/models", {"limit": 1000, **({"after_id": after} if after else {})}),
                        {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}, deadline) or {}
            models += [{"id": m["id"], "name": m.get("display_name") or ""} for m in body.get("data", [])
                       if isinstance(m, dict) and isinstance(m.get("id"), str)]
            if not body.get("has_more") or not body.get("last_id"):
                break
            after = body["last_id"]
    elif kind == "gemini":
        token = None
        for _ in range(MAX_PAGES):
            body = _get(_join(base, "/models", {"pageSize": 1000, **({"pageToken": token} if token else {})}),
                        {"x-goog-api-key": key}, deadline) or {}
            models += [{"id": m["name"].removeprefix("models/"), "name": m.get("displayName") or ""}
                       for m in body.get("models", []) if isinstance(m, dict) and isinstance(m.get("name"), str)
                       and "generateContent" in (m.get("supportedGenerationMethods") or [])]
            token = body.get("nextPageToken")
            if not token:
                break
    elif kind == "ollama":
        body = _get(_join(base.removesuffix("/v1"), "/api/tags"), {}, deadline)
        models = [{"id": m["name"], "name": ""} for m in (body or {}).get("models", [])
                  if isinstance(m, dict) and isinstance(m.get("name"), str)]
    if not models:
        raise SynedaraError(f"{provider} listed no model this credential can use")
    return sorted({m["id"]: m for m in models}.values(), key=lambda m: m["id"])


def closest(model, models, n=3):
    import difflib
    return difflib.get_close_matches(model, [m["id"] for m in models], n=n, cutoff=0.4)
