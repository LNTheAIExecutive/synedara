"""The model listing asked from each LLM provider (SYN-49 AC-1, AC-2, AC-9), against a fake provider on port 0:
success per listing kind, a refused key, a timeout, and a provider without a listing."""
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from synedara_cli import models
from synedara_cli.util import SynedaraError

KEY = "sk-a-provider-key"


class FakeProvider:
    def __init__(self):
        self.requests = []
        self.delay = 0
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                provider.requests.append((url.path, query, dict(self.headers)))
                time.sleep(provider.delay)
                authorised = (self.headers.get("Authorization") == f"Bearer {KEY}"
                              or self.headers.get("x-api-key") == KEY or self.headers.get("x-goog-api-key") == KEY)
                if url.path == "/api/tags":
                    return self.answer(200, {"models": [{"name": "gemma3:12b"}, {"name": "llama3.2:3b"}]})
                if not authorised:
                    return self.answer(401, {"error": "invalid key"})
                if url.path == "/v1/models" and "anthropic-version" in self.headers:
                    if query.get("after_id") == "claude-b":
                        return self.answer(200, {"data": [{"id": "claude-c", "display_name": "Claude C"}],
                                                 "has_more": False})
                    return self.answer(200, {"data": [{"id": "claude-a", "display_name": "Claude A"},
                                                      {"id": "claude-b", "display_name": "Claude B"}],
                                             "has_more": True, "last_id": "claude-b"})
                if url.path == "/v1/models":
                    return self.answer(200, {"data": [{"id": "gpt-b"}, {"id": "gpt-a"}, {"id": "gpt-a"}]})
                if url.path == "/moved/v1/models":
                    self.send_response(302)
                    self.send_header("Location", "http://elsewhere.invalid/v1/models")
                    self.end_headers()
                    return None
                if url.path == "/big/v1/models":
                    return self.answer(200, {"data": [{"id": "x" * 1000}] * 30})
                if url.path == "/api/v1/models/user":
                    return self.answer(200, {"data": [{"id": "vendor/allowed", "name": "Allowed"}]})
                if url.path == "/v1beta/models":
                    return self.answer(200, {"models": [
                        {"name": "models/gemini-x", "displayName": "Gemini X",
                         "supportedGenerationMethods": ["generateContent"]},
                        {"name": "models/embedding-y", "supportedGenerationMethods": ["embedContent"]}]})
                return self.answer(404, {})

            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except BrokenPipeError:
                    pass  # the client gave up (the timeout test)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ModelListingTest(unittest.TestCase):
    def setUp(self):
        self.provider = FakeProvider()
        self.addCleanup(self.provider.close)

    def test_each_listing_kind(self):
        base = self.provider.base
        self.assertEqual([m["id"] for m in models.fetch("openai", KEY, base + "/v1")], ["gpt-a", "gpt-b"])
        self.assertEqual(models.fetch("anthropic", KEY, base),  # the SDK's base, without /v1
                         [{"id": "claude-a", "name": "Claude A"}, {"id": "claude-b", "name": "Claude B"},
                          {"id": "claude-c", "name": "Claude C"}])  # every page
        self.assertEqual(models.fetch("gemini", KEY, base + "/v1beta"), [{"id": "gemini-x", "name": "Gemini X"}])
        self.assertEqual([m["id"] for m in models.fetch("ollama", "", base)], ["gemma3:12b", "llama3.2:3b"])
        for path, query, headers in self.provider.requests:
            self.assertNotIn(KEY, json.dumps(query))  # never in a URL

    def test_a_refused_key_says_so_without_the_key(self):
        with self.assertRaises(SynedaraError) as e:
            models.fetch("openai", "a-wrong-key", self.provider.base + "/v1")
        self.assertIn("refused the credential (HTTP 401)", str(e.exception))
        self.assertNotIn("a-wrong-key", str(e.exception))

    def test_a_provider_that_does_not_answer_in_time(self):
        self.provider.delay = 2
        with mock.patch.object(models, "TIMEOUT", 0.5):
            started = time.monotonic()
            with self.assertRaises(SynedaraError) as e:
                models.fetch("openai", KEY, self.provider.base + "/v1")
        self.assertLess(time.monotonic() - started, 2)
        self.assertIn("could not be reached", str(e.exception))

    def test_a_provider_without_a_listing(self):
        self.assertIsNone(models.listing("bedrock"))
        with self.assertRaises(SynedaraError) as e:
            models.fetch("bedrock", KEY)
        self.assertIn("type the model", str(e.exception))

    def test_a_local_server_needs_its_address(self):
        with self.assertRaises(SynedaraError) as e:
            models.fetch("ollama", "")
        self.assertIn("base URL", str(e.exception))

    def test_openrouter_lists_the_models_this_key_may_use(self):
        self.assertEqual(models.fetch("openrouter", KEY, self.provider.base + "/api/v1"),
                         [{"id": "vendor/allowed", "name": "Allowed"}])
        self.assertEqual(self.provider.requests[-1][0], "/api/v1/models/user")

    def test_a_bare_lm_studio_address_gets_v1_as_the_engine_gives_it(self):
        self.assertEqual([m["id"] for m in models.fetch("lmstudio", KEY, self.provider.base)], ["gpt-a", "gpt-b"])
        self.assertEqual(self.provider.requests[-1][0], "/v1/models")

    def test_one_fetch_has_a_deadline_over_every_page(self):
        self.provider.delay = 0.3
        with mock.patch.object(models, "DEADLINE", 0.4):
            with self.assertRaises(SynedaraError) as e:
                models.fetch("anthropic", KEY, self.provider.base)  # two pages: the second is past it
        self.assertIn("did not finish listing its models within", str(e.exception))

    def test_an_operator_anthropic_address_is_the_sdks_without_v1(self):
        self.assertEqual(len(models.fetch("anthropic", KEY, self.provider.base)), 3)
        self.assertEqual(self.provider.requests[0][0], "/v1/models")

    def test_an_ollama_address_with_a_trailing_slash(self):
        models.fetch("ollama", "", self.provider.base + "/v1/")
        self.assertEqual(self.provider.requests[-1][0], "/api/tags")

    def test_a_redirect_is_not_followed_with_the_key(self):
        with self.assertRaises(SynedaraError) as e:
            models.fetch("openai", KEY, self.provider.base + "/moved/v1")
        self.assertIn("redirect (HTTP 302) to http://elsewhere.invalid/v1/models", str(e.exception))

    def test_an_answer_too_large_is_refused(self):
        with mock.patch.object(models, "MAX_BYTES", 1000):
            with self.assertRaises(SynedaraError) as e:
                models.fetch("openai", KEY, self.provider.base + "/big/v1")
        self.assertIn("larger than 1000 bytes", str(e.exception))

    def test_a_server_that_is_not_http_and_a_login_never_shown(self):
        import socket
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)

        def banner():
            conn, _ = listener.accept()
            conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")
            conn.close()
        threading.Thread(target=banner, daemon=True).start()
        port = listener.getsockname()[1]
        with self.assertRaises(SynedaraError) as e:
            models.fetch("openai", KEY, f"http://127.0.0.1:{port}/v1")
        self.assertIn("no valid HTTP answer", str(e.exception))
        with self.assertRaises(SynedaraError) as e:
            models.fetch("openai", KEY, f"http://user:s3cret@127.0.0.1:{port}/v1")
        self.assertIn("holds a login", str(e.exception))
        self.assertNotIn("s3cret", str(e.exception))
        self.assertEqual(models._shown("http://u:p@[::1]:8080/v1?key=k"), "http://[::1]:8080/v1")

    def test_closest_matches(self):
        listed = [{"id": "gpt-4o-mini"}, {"id": "gpt-4o"}, {"id": "o3"}]
        self.assertEqual(models.closest("gpt-4o-mni", listed)[0], "gpt-4o-mini")


if __name__ == "__main__":
    unittest.main()
