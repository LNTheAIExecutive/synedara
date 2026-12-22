"""The Synedara Console foundation (guide Phase 7.0, 7.2): listener, TLS, setup and login, sessions, CSRF,
throttling, jobs, the change log page, layout, supervision and the password reset."""
import contextlib
import http.cookiejar
import io
import json
import os
import re
import ssl
import stat
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from synedara_cli.settings import CONSOLE_KEYS, Install, validate
from synedara_cli.util import write_env
from synedara_console import auth, jobs, server

from .support import REPO, FakeRunner, result, runtime_dir, starts, write_settings

CLI = REPO / "ops" / "synedara"
PASSWORD = "a-long-test-password"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ConsoleHarness(unittest.TestCase):
    """A runtime directory with a minimal install, and a Console serving it on a free port."""

    tls = None

    def setUp(self):
        self.tmp = runtime_dir()
        self.runtime = Path(self.tmp.name) / "rt"
        self.runtime.mkdir(mode=0o700)
        write_settings(self.runtime, {"SYNEDARA_CONSOLE_PORT": "0", **(self.tls or {})},
                       [{"id": "test-a"}, {"id": "test-b"}])
        self.install = Install(self.runtime)
        # The home page reads the stack and the engine; here neither exists, and no test touches Docker.
        from synedara_console import health_page
        for name, effect in (("services", lambda install: []),
                             ("engine_version", server.SynedaraError("no engine in this test"))):
            patcher = mock.patch.object(health_page, name, side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = server.make_server(self.install, port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.scheme = "https" if self.tls else "http"
        self.jar = http.cookiejar.CookieJar()
        handlers = [urllib.request.HTTPCookieProcessor(self.jar), NoRedirect]
        if self.tls:
            context = ssl.create_default_context(cafile=self.tls["SYNEDARA_CONSOLE_TLS_CERT"])
            context.check_hostname = False
            handlers.append(urllib.request.HTTPSHandler(context=context))
        self.opener = urllib.request.build_opener(*handlers)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, path, data=None, headers=None):
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(f"{self.scheme}://127.0.0.1:{self.port}{path}", data=body,
                                     headers=headers or {})
        try:
            with self.opener.open(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, dict(e.headers), e.read().decode()

    def csrf(self, html):
        return re.search(r'name="csrf" value="([^"]+)"', html).group(1)

    def set_up_account(self):
        code = auth.Accounts(self.install).new_setup_code()
        status, headers, html = self.request("/setup")
        self.assertEqual(status, 200)
        status, headers, html = self.request("/setup", {"csrf": self.csrf(html), "code": code, "user": "admin",
                                                        "password": PASSWORD, "password2": PASSWORD})
        self.assertEqual(status, 303, html)
        return code

    def log_in(self, user="admin", password=PASSWORD):
        status, headers, html = self.request("/login")
        return self.request("/login", {"csrf": self.csrf(html), "user": user, "password": password})


class SetupAndLoginTest(ConsoleHarness):
    def test_without_an_account_every_page_leads_to_setup(self):
        for path in ("/", "/jobs", "/changes", "/login"):
            status, headers, _ = self.request(path)
            self.assertEqual((status, headers.get("Location")), (303, "/setup"), path)

    def test_setup_code_is_single_use_and_limited(self):
        accounts = auth.Accounts(self.install)
        code = accounts.new_setup_code()
        self.assertRegex(code, r"^[A-Z0-9]{5}(-[A-Z0-9]{5}){3}$")
        mode = stat.S_IMODE(os.stat(self.runtime / "console" / "setup.json").st_mode)
        self.assertEqual(mode, 0o600)
        self.assertNotIn(code, (self.runtime / "console" / "setup.json").read_text())  # only its hash
        status, _, html = self.request("/setup")
        status, _, html = self.request("/setup", {"csrf": self.csrf(html), "code": "WRONG-CODE0-00000-00000",
                                                  "user": "admin", "password": PASSWORD, "password2": PASSWORD})
        self.assertEqual(status, 400)
        self.assertIn('role="alert"', html)
        self.set_up_account_with(code)
        status, _, html = self.request("/setup")
        self.assertEqual(status, 303)  # an account exists: setup only with a new code (reset)

    def set_up_account_with(self, code):
        status, _, html = self.request("/setup")
        status, _, html = self.request("/setup", {"csrf": self.csrf(html), "code": code, "user": "admin",
                                                  "password": PASSWORD, "password2": PASSWORD})
        self.assertEqual(status, 303, html)

    def test_too_many_wrong_codes_end_the_code(self):
        accounts = auth.Accounts(self.install)
        code = accounts.new_setup_code()
        for _ in range(auth.MAX_BAD_CODES):
            self.assertFalse(accounts.use_setup_code("WRONG"))
        self.assertFalse(accounts.use_setup_code(code))

    def test_short_or_mismatched_passwords_are_refused(self):
        code = auth.Accounts(self.install).new_setup_code()
        for password, password2 in (("short", "short"), (PASSWORD, PASSWORD + "x")):
            status, _, html = self.request("/setup")
            status, _, html = self.request("/setup", {"csrf": self.csrf(html), "code": code, "user": "admin",
                                                      "password": password, "password2": password2})
            self.assertEqual(status, 400)
        self.assertFalse(auth.Accounts(self.install).exists())

    def test_login_session_cookie_and_logout(self):
        self.set_up_account()
        self.jar.clear()
        status, headers, _ = self.request("/")
        self.assertEqual((status, headers.get("Location")), (303, "/login"))
        status, headers, _ = self.log_in()
        self.assertEqual(status, 303)
        cookie = headers["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, cookie)
        self.assertNotIn("Secure", cookie)
        status, _, html = self.request("/")
        self.assertEqual(status, 200)
        status, headers, _ = self.request("/logout", {"csrf": self.csrf(html)})
        self.assertEqual(status, 303)
        self.assertEqual(self.request("/")[0], 303)

    def test_account_file_holds_only_a_hash(self):
        self.set_up_account()
        text = (self.runtime / "console" / "admin.json").read_text()
        self.assertNotIn(PASSWORD, text)
        self.assertEqual(stat.S_IMODE(os.stat(self.runtime / "console" / "admin.json").st_mode), 0o600)
        self.assertTrue(auth.Accounts(self.install).check("admin", PASSWORD))
        self.assertFalse(auth.Accounts(self.install).check("admin", PASSWORD + "x"))

    def test_wrong_passwords_are_throttled(self):
        self.set_up_account()
        self.jar.clear()
        for _ in range(auth.MAX_BAD_LOGINS):
            self.assertEqual(self.log_in(password="wrong-password-xx")[0], 400)
        self.assertEqual(self.log_in()[0], 429)  # even the right password, until the lockout ends
        with mock.patch.object(auth, "now", lambda: time.time() + auth.LOCKOUT_SECONDS + 1):
            self.assertEqual(self.log_in()[0], 303)

    def test_state_changes_need_the_csrf_token(self):
        self.set_up_account()
        self.request("/")
        status, _, _ = self.request("/logout", {"csrf": "not-the-token"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("/logout", {})
        self.assertEqual(status, 403)
        self.assertEqual(self.request("/")[0], 200)  # still signed in

    def test_sessions_expire_when_idle(self):
        self.set_up_account()
        self.assertEqual(self.request("/")[0], 200)
        with mock.patch.object(server, "clock", lambda: time.monotonic() + server.SESSION_IDLE_SECONDS + 1):
            status, headers, _ = self.request("/")
        self.assertEqual((status, headers.get("Location")), (303, "/login"))

    def test_reset_password_ends_sessions_and_sets_a_new_password(self):
        self.set_up_account()
        self.assertEqual(self.request("/")[0], 200)
        done = subprocess.run([sys.executable, str(CLI), "--runtime-dir", str(self.runtime), "console",
                               "reset-password"], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        code = re.search(r"[A-Z0-9]{5}(-[A-Z0-9]{5}){3}", done.stdout).group(0)
        self.assertEqual(self.request("/")[0], 303)  # every session ended
        status, _, html = self.request("/setup")
        self.assertEqual(status, 200)
        status, _, html = self.request("/setup", {"csrf": self.csrf(html), "code": code, "user": "admin",
                                                  "password": "another-long-password", "password2":
                                                  "another-long-password"})
        self.assertEqual(status, 303, html)
        self.assertTrue(auth.Accounts(self.install).check("admin", "another-long-password"))
        self.assertFalse(auth.Accounts(self.install).use_setup_code(code))  # single use

    def test_security_headers(self):
        status, headers, _ = self.request("/setup")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertIn("default-src 'self'", headers.get("Content-Security-Policy", ""))
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")


class HardeningTest(ConsoleHarness):
    """Review findings of SYN-20: each one held here."""

    def raw(self, data, source="127.0.0.1", host=None):
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=10, source_address=(source, 0)) as s:
            s.sendall(data)
            chunks = []
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks).decode(errors="replace")

    def test_a_negative_length_is_refused_unread(self):
        answer = self.raw(b"POST /login HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -1\r\n\r\n" + b"x" * 1000)
        self.assertTrue(answer.startswith("HTTP/1.0 413") or answer.startswith("HTTP/1.1 413"), answer[:80])

    def test_parallel_wrong_passwords_cannot_pass_the_limit(self):
        self.set_up_account()
        self.jar.clear()
        status, _, html = self.request("/login")
        csrf = self.csrf(html)
        results = []

        def attempt():
            results.append(self.request("/login", {"csrf": csrf, "user": "admin", "password": "wrong-password-xx"})[0])
        threads = [threading.Thread(target=attempt) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertLessEqual(sum(1 for s in results if s in (400, 503)), auth.MAX_BAD_LOGINS, results)
        self.assertIn(429, results)

    def test_after_a_reset_the_old_password_no_longer_signs_in(self):
        self.set_up_account()
        self.jar.clear()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            from synedara_cli.main import main
            self.assertEqual(main(["--runtime-dir", str(self.runtime), "console", "reset-password"]), 0)
        status, _, html = self.log_in()
        self.assertEqual(status, 403)
        self.assertIn("reset is pending", html)
        code = re.search(r"[A-Z0-9]{5}(-[A-Z0-9]{5}){3}", out.getvalue()).group(0)
        status, _, html = self.request("/setup")
        self.assertEqual(status, 200)
        status, _, _ = self.request("/setup", {"csrf": self.csrf(html), "code": code, "user": "admin",
                                               "password": "the-new-long-password", "password2": "the-new-long-password"})
        self.assertEqual(status, 303)
        actions = [json.loads(l)["action"] for l in (self.runtime / "console" / "changes.jsonl").read_text().splitlines()]
        self.assertEqual(actions, ["console account created", "console reset-password", "console password set"])

    def test_an_idle_connection_is_closed(self):
        import socket
        with mock.patch.object(server, "SOCKET_TIMEOUT_SECONDS", 1), mock.patch.object(server.Handler, "timeout", 1):
            with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
                started = time.monotonic()
                self.assertEqual(s.recv(1), b"")  # the server closed it
                self.assertLess(time.monotonic() - started, 8)

    def test_unknown_host_names_are_refused(self):
        self.assertEqual(self.request("/setup", headers={"Host": "rebound.attacker.test"})[0], 421)
        for host in ("127.0.0.1", f"127.0.0.1:{self.port}", "localhost", "[::1]:8754"):
            self.assertNotEqual(self.request("/setup", headers={"Host": host})[0], 421, host)

    def test_a_flood_from_one_address_keeps_other_forms(self):
        self.set_up_account()
        self.jar.clear()
        status, _, html = self.request("/login")
        csrf = self.csrf(html)
        for _ in range(server.MAX_PRE_TOKENS_PER_ADDRESS + 10):
            self.raw(b"GET /login HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n", source="127.0.0.2")
        self.assertEqual(self.request("/login", {"csrf": csrf, "user": "admin", "password": PASSWORD})[0], 303)

    def test_wrong_setup_codes_are_limited_per_address(self):
        code = auth.Accounts(self.install).new_setup_code()
        status, _, html = self.request("/setup")
        csrf = self.csrf(html)
        form = {"csrf": csrf, "user": "admin", "password": PASSWORD, "password2": PASSWORD}
        for _ in range(auth.MAX_BAD_LOGINS):
            self.assertEqual(self.request("/setup", {**form, "code": "WRONG-WRONG-WRONG-WRONG"})[0], 400)
        self.assertEqual(self.request("/setup", {**form, "code": code})[0], 429)
        with mock.patch.object(auth, "now", lambda: time.time() + auth.LOCKOUT_SECONDS + 1):
            self.assertTrue(auth.Accounts(self.install).setup_open())
        self.assertTrue(auth.Accounts(self.install).setup_open())  # the code itself is still open for others

    def test_failures_show_no_details(self):
        self.set_up_account()
        self.jar.clear()
        status, _, html = self.request("/login")
        csrf = self.csrf(html)
        (self.runtime / "console" / "admin.json").write_text("not json")
        status, _, html = self.request("/login", {"csrf": csrf, "user": "admin", "password": PASSWORD})
        self.assertEqual(status, 500)
        self.assertNotIn(str(self.runtime), html)
        self.assertIn("console.log", html)

    def test_odd_progress_offsets_are_harmless(self):
        self.set_up_account()
        job_id = jobs.start(self.install, {"command": ["client", "version"]}, user="admin")
        for after in ("%C2%B2", "-3", "abc"):
            self.assertEqual(self.request(f"/jobs/{job_id}/events?after={after}")[0], 200, after)

    def test_a_page_form_starts_a_job(self):
        self.set_up_account()
        status, _, html = self.request("/")
        status, headers, _ = self.request("/jobs", {"csrf": self.csrf(html),
                                                    "request": json.dumps({"command": ["client", "version"]})})
        self.assertEqual(status, 303)
        job_id = headers["Location"].rsplit("/", 1)[-1]
        self.assertEqual(jobs.status(self.install, job_id)["request"]["user"], "admin")
        status, _, _ = self.request("/jobs", {"csrf": self.csrf(html), "request": "not json"})
        self.assertEqual(status, 400)

    def test_the_confirmation_step_lists_changes_and_repeats_the_request(self):
        from synedara_console import pages
        html = pages.confirm_page("admin", "token", "Delete bank", ["bank test-b: <deleted>"],
                                  {"command": ["bank", "delete"], "options": {"bank_id": "test-b"}}, ["bank-delete"])
        self.assertIn("bank test-b: &lt;deleted&gt;", html)
        value = re.search(r'name="request" value="([^"]+)"', html).group(1)
        import html as html_module
        request = json.loads(html_module.unescape(value))
        self.assertEqual(request["confirm"], ["bank-delete"])
        self.assertIn('action="/jobs"', html)

    def test_a_reused_pid_is_not_the_job(self):
        jobs_dir = self.runtime / "console" / "jobs"
        jobs_dir.mkdir(parents=True, mode=0o700)
        (jobs_dir / "reused.json").write_text(json.dumps({"id": "reused", "command": ["guard"], "user": "admin",
                                                          "started": "t", "pid": os.getpid(), "process_start": 1,
                                                          "request": {}}))
        self.assertEqual(jobs.status(self.install, "reused")["status"], "interrupted")

    def test_old_job_files_are_removed(self):
        job_id = jobs.start(self.install, {"command": ["client", "version"]}, user="admin")
        deadline = time.monotonic() + 60
        while jobs.status(self.install, job_id)["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.2)
        old = time.time() - (jobs.KEEP_DAYS + 1) * 86400
        for suffix in (".json", ".jsonl"):
            os.utime(self.runtime / "console" / "jobs" / f"{job_id}{suffix}", (old, old))
        self.assertEqual(jobs.recent(self.install), [])
        self.assertFalse((self.runtime / "console" / "jobs" / f"{job_id}.jsonl").exists())


class LayoutTest(ConsoleHarness):
    def test_pages_are_accessible_and_self_contained(self):
        self.set_up_account()
        for path in ("/", "/jobs", "/changes"):
            status, _, html = self.request(path)
            self.assertEqual(status, 200, path)
            self.assertIn('<a class="skip" href="#main">', html)
            self.assertIn('<main id="main"', html)
            self.assertIn("<nav", html)
            self.assertNotIn("Hindsight", html[html.index("</main>"):])  # the pages carry no credit line
            self.assertNotRegex(html, r'(src|href)="(https?:)?//')  # nothing from outside the Console
            self.assertIn('src="/static/synedara-logo-color-dark.svg" alt="Synedara"', html)  # on the dark rail
        self.jar.clear()
        status, _, html = self.request("/login")
        ids = set(re.findall(r'<input[^>]* id="([^"]+)"', html))
        labelled = set(re.findall(r'<label for="([^"]+)"', html))
        self.assertTrue(ids)
        self.assertEqual(ids - labelled, set())
        css = (REPO / "ops" / "synedara_console" / "static" / "console.css").read_text()
        self.assertIn(":focus-visible", css)
        for name in ("console.css", "console.js"):
            text = (REPO / "ops" / "synedara_console" / "static" / name).read_text()
            self.assertNotRegex(text, r"https?://")
        status, headers, _ = self.request("/static/console.css")
        self.assertEqual(status, 200)
        self.assertIn('<link rel="icon" href="/static/favicon.svg"', html)  # the brand's icon and logo
        self.assertIn('src="/static/synedara-logo-color-light.svg" alt="Synedara"', html)
        for name in ("favicon.svg", "synedara-logo-color-light.svg", "synedara-logo-color-dark.svg"):
            status, headers, _ = self.request(f"/static/{name}")
            self.assertEqual((status, headers["Content-Type"]), (200, "image/svg+xml"))
        self.assertEqual(server.STATIC_TYPES[".ico"], "image/x-icon")
        self.assertTrue((REPO / "ops" / "synedara_console" / "static" / "favicon.ico").is_file())
        self.assertEqual(self.request("/static/../server.py")[0], 404)

    def test_field_errors_are_announced(self):
        auth.Accounts(self.install).new_setup_code()
        status, _, html = self.request("/setup")
        status, _, html = self.request("/setup", {"csrf": self.csrf(html), "code": "", "user": "",
                                                  "password": "", "password2": ""})
        self.assertEqual(status, 400)
        self.assertIn('role="alert"', html)
        self.assertRegex(html, r'aria-describedby="[^"]*\bcode-error\b')
        self.assertIn('id="code-error"', html)


class TlsTest(ConsoleHarness):
    def setUp(self):
        self.certs = runtime_dir()
        cert, key = Path(self.certs.name, "cert.pem"), Path(self.certs.name, "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                        "-out", str(cert), "-days", "1", "-subj", "/CN=127.0.0.1",
                        "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
        self.tls = {"SYNEDARA_CONSOLE_TLS": "on", "SYNEDARA_CONSOLE_TLS_CERT": str(cert),
                    "SYNEDARA_CONSOLE_TLS_KEY": str(key)}
        super().setUp()

    def tearDown(self):
        super().tearDown()
        self.certs.cleanup()

    def test_https_and_a_secure_cookie(self):
        self.set_up_account()
        self.jar.clear()
        status, headers, _ = self.log_in()
        self.assertEqual(status, 303)
        self.assertIn("Secure", headers["Set-Cookie"])

    def test_a_missing_or_mismatched_pair_is_refused(self):
        other = runtime_dir()
        self.addCleanup(other.cleanup)
        key2 = Path(other.name, "key2.pem")
        subprocess.run(["openssl", "genrsa", "-out", str(key2), "2048"], check=True, capture_output=True)
        for cert, key, message in ((self.tls["SYNEDARA_CONSOLE_TLS_CERT"], str(Path(other.name, "missing.pem")),
                                    "SYNEDARA_CONSOLE_TLS_KEY"),
                                   (self.tls["SYNEDARA_CONSOLE_TLS_CERT"], str(key2), "do not match")):
            write_settings(self.runtime, {"SYNEDARA_CONSOLE_PORT": "0", **self.tls,
                                          "SYNEDARA_CONSOLE_TLS_KEY": key}, [{"id": "test-a"}])
            with self.assertRaises(server.SynedaraError) as refused:
                server.make_server(Install(self.runtime), port=0)
            self.assertIn(message, str(refused.exception))

    def test_an_unreadable_key_is_named(self):
        key = Path(self.tls["SYNEDARA_CONSOLE_TLS_KEY"])
        key.chmod(0)
        try:
            if os.access(key, os.R_OK):
                self.skipTest("running as root: every file is readable")
            with self.assertRaises(server.SynedaraError) as refused:
                server.make_server(Install(self.runtime), port=0)
            self.assertIn("SYNEDARA_CONSOLE_TLS_KEY", str(refused.exception))
        finally:
            key.chmod(0o600)


class SettingsTest(unittest.TestCase):
    def settings(self, **extra):
        from synedara_cli.util import read_env
        base = {**read_env(REPO / "stack" / "images.env"), **read_env(REPO / "stack" / "defaults.env")}
        return {**base, **extra}

    def test_defaults_and_validation(self):
        settings = validate(self.settings(), [{"id": "test-a"}])
        self.assertEqual((settings["SYNEDARA_CONSOLE_BIND"], settings["SYNEDARA_CONSOLE_PORT"],
                          settings["SYNEDARA_CONSOLE_TLS"]), ("0.0.0.0", "8754", "off"))
        for extra, message in (({"SYNEDARA_CONSOLE_PORT": "8750"}, "same port"),
                               ({"SYNEDARA_CONSOLE_TLS": "yes"}, "SYNEDARA_CONSOLE_TLS"),
                               ({"SYNEDARA_CONSOLE_TLS": "on"}, "SYNEDARA_CONSOLE_TLS_CERT")):
            with self.assertRaises(Exception) as refused:
                validate(self.settings(**extra), [{"id": "test-a"}])
            self.assertIn(message, str(refused.exception))

    def test_preflight_checks_the_console_port(self):
        from synedara_cli import preflight
        names = [name for name, _, _ in preflight.listeners(self.settings())]
        self.assertIn("Synedara Console", names)


class JobsTest(ConsoleHarness):
    def wait_for(self, job_id, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            record = jobs.status(self.install, job_id)
            if record["status"] != "running":
                return record
            time.sleep(0.2)
        self.fail("the job did not finish")

    def test_a_running_job_is_cancelled(self):
        sleeper = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        job_id = "c" * 32
        folder = self.runtime / "console" / "jobs"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{job_id}.json").write_text(json.dumps({
            "id": job_id, "command": ["client", "enroll"], "pid": sleeper.pid,
            "process_start": jobs.process_start(sleeper.pid), "cleanup": []}))
        self.assertEqual(jobs.status(self.install, job_id)["status"], "running")
        with mock.patch.object(jobs.os, "killpg", side_effect=lambda pid, sig: os.kill(pid, sig)):
            jobs.cancel(self.install, job_id)  # the sleeper has no session of its own: signalled alone here
        self.assertEqual(sleeper.wait(timeout=10), -15)  # SIGTERM
        record = jobs.status(self.install, job_id)
        self.assertEqual((record["status"], record.get("cancelled")), ("interrupted", True))
        with self.assertRaisesRegex(server.SynedaraError, "not running"):
            jobs.cancel(self.install, job_id)  # never a signal to a pid that may be another process now
        # the whole process group: a job's children (docker, the listener) stop with it
        group = subprocess.Popen(["sh", "-c", "sleep 60 & wait"], start_new_session=True)
        self.addCleanup(lambda: (group.kill(), group.wait()))
        (folder / f"{'d' * 32}.json").write_text(json.dumps({
            "id": "d" * 32, "command": ["client", "enroll"], "pid": group.pid,
            "process_start": jobs.process_start(group.pid), "cleanup": []}))
        with mock.patch.object(jobs.os, "killpg") as killpg:
            jobs.cancel(self.install, "d" * 32)
        killpg.assert_called_once_with(group.pid, jobs.signal.SIGTERM)

    def test_a_job_that_cannot_start_leaves_no_input(self):
        inputs = self.runtime / "console" / "rules-left.md"
        inputs.parent.mkdir(exist_ok=True)
        inputs.write_text("x")
        with mock.patch.object(jobs.subprocess, "Popen", side_effect=OSError("no processes left")):
            with self.assertRaisesRegex(server.SynedaraError, "cannot start the job"):
                jobs.start(self.install, {"command": ["instructions"]}, user="admin", cleanup=[inputs])
        self.assertFalse(inputs.exists())

    def test_a_job_runs_on_its_own_and_its_result_stays(self):
        job_id = jobs.start(self.install, {"command": ["client", "version"]}, user="admin")
        record = self.wait_for(job_id)
        self.assertEqual(record["status"], "ok")
        self.assertEqual(record["result"]["exit_code"], 0)
        self.assertTrue(any(e.get("event") == "line" for e in record["events"]))
        for suffix in (".json", ".jsonl"):
            self.assertEqual(stat.S_IMODE(os.stat(self.runtime / "console" / "jobs" / f"{job_id}{suffix}").st_mode),
                             0o600)
        self.set_up_account()
        status, _, html = self.request(f"/jobs/{job_id}")
        self.assertEqual(status, 200)
        self.assertIn("ok", html)
        status, _, body = self.request(f"/jobs/{job_id}/events?after=0")
        events = json.loads(body)
        self.assertEqual(events["status"], "ok")
        self.assertTrue(events["events"])
        status, _, html = self.request("/jobs")
        self.assertIn(job_id, html)

    def test_a_job_is_run_as_the_console_user(self):
        job_id = jobs.start(self.install, {"command": ["client", "version"], "source": "cli", "user": "x"},
                            user="admin")
        record = jobs.status(self.install, job_id)
        self.assertEqual((record["request"]["source"], record["request"]["user"]), ("console", "admin"))
        self.wait_for(job_id)

    def test_a_dead_job_without_a_result_is_interrupted(self):
        jobs_dir = self.runtime / "console" / "jobs"
        jobs_dir.mkdir(parents=True, mode=0o700)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        (jobs_dir / "dead.json").write_text(json.dumps({"id": "dead", "command": ["guard"], "user": "admin",
                                                        "started": "2026-10-30T00:00:00+00:00", "pid": dead.pid,
                                                        "request": {"command": ["guard"]}}))
        (jobs_dir / "dead.jsonl").write_text(json.dumps({"event": "line", "stream": "out", "text": "x"}) + "\n")
        self.assertEqual(jobs.status(self.install, "dead")["status"], "interrupted")

    def test_inputs_are_deleted_when_a_job_has_ended_and_never_outside_the_console(self):
        jobs_dir = self.runtime / "console" / "jobs"
        jobs_dir.mkdir(parents=True, mode=0o700)
        inside = self.runtime / "console" / "ai-input-x"
        inside.mkdir()
        (inside / "llm.env").write_text("HINDSIGHT_API_LLM_API_KEY=k\n")
        outside = Path(self.tmp.name, "operator-file.env")
        outside.write_text("keep me\n")
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        (jobs_dir / "never-started.json").write_text(json.dumps({
            "id": "never-started", "command": ["configure"], "user": "admin", "started": "t", "pid": dead.pid,
            "request": {}, "cleanup": [str(inside), str(outside)]}))
        self.assertEqual(jobs.status(self.install, "never-started")["status"], "interrupted")
        self.assertFalse(inside.exists())
        self.assertTrue(outside.exists())
        self.assertNotIn("cleanup", json.loads((jobs_dir / "never-started.json").read_text()))

    def test_unknown_job_ids_are_not_found(self):
        self.set_up_account()
        for job_id in ("nope", "..%2Fadmin", "a" * 300):
            self.assertEqual(self.request(f"/jobs/{job_id}")[0], 404, job_id)


class ChangeLogPageTest(ConsoleHarness):
    def test_the_change_log_is_shown_newest_first(self):
        folder = self.runtime / "console"
        folder.mkdir(exist_ok=True)
        entries = [{"time": f"2026-10-30T10:0{i}:00+00:00", "user": "admin", "source": "console",
                    "action": "configure", "options": ["bank"], "target": [], "outcome": "ok", "exit_code": 0,
                    "changed": ["banks.json"]} for i in range(3)]
        (folder / "changes.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries))
        self.set_up_account()
        status, _, html = self.request("/changes")
        self.assertEqual(status, 200)
        self.assertLess(html.index("10:02:00"), html.index("10:00:00"))
        self.assertIn("configure", html)
        self.assertIn("banks.json", html)

    def test_markup_in_entries_is_escaped(self):
        folder = self.runtime / "console"
        folder.mkdir(exist_ok=True)
        (folder / "changes.jsonl").write_text(json.dumps({"time": "t", "user": "<script>x</script>",
                                                          "source": "cli", "action": "a", "options": [],
                                                          "target": [], "outcome": "ok", "exit_code": 0,
                                                          "changed": []}) + "\n")
        self.set_up_account()
        html = self.request("/changes")[2]
        self.assertNotIn("<script>x</script>", html)
        self.assertIn("&lt;script&gt;", html)


class ServiceTest(unittest.TestCase):
    """console start | status | stop | ensure (real processes) and enable | disable (crontab)."""

    def setUp(self):
        self.tmp = runtime_dir()
        self.runtime = Path(self.tmp.name) / "rt"
        self.runtime.mkdir(mode=0o700)
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        write_settings(self.runtime, {"SYNEDARA_CONSOLE_BIND": "127.0.0.1",
                                      "SYNEDARA_CONSOLE_PORT": str(self.port)}, [{"id": "test-a"}])

    def tearDown(self):
        self.cli("console", "stop")
        self.tmp.cleanup()

    def cli(self, *args):
        return subprocess.run([sys.executable, str(CLI), "--runtime-dir", str(self.runtime), *args],
                              capture_output=True, text=True, timeout=60)

    def test_ensure_clears_what_finished_jobs_left(self):
        from synedara_console import jobs as console_jobs, service
        install = Install(self.runtime)
        inputs = self.runtime / "console" / "uploads-left"
        inputs.mkdir(parents=True)
        jobs_dir = self.runtime / "console" / "jobs"
        jobs_dir.mkdir()
        (jobs_dir / f"{'a' * 32}.json").write_text(json.dumps({"id": "a" * 32, "command": ["ingest"], "pid": 1,
                                                                "process_start": "0", "cleanup": [str(inputs)]}))
        (jobs_dir / f"{'a' * 32}.jsonl").write_text(json.dumps({"event": "result", "outcome": "ok"}) + "\n")
        with mock.patch.object(service, "running_pid", return_value=1):
            service.cmd_console(install, None, mock.Mock(action="ensure"))
        self.assertFalse(inputs.exists())
        self.assertNotIn("cleanup", console_jobs.status(install, "a" * 32))

    def test_start_status_stop_and_ensure(self):
        done = self.cli("console", "start")
        self.assertEqual(done.returncode, 0, done.stderr)
        status = self.cli("console", "status")
        self.assertEqual(status.returncode, 0)
        self.assertIn(f"http://127.0.0.1:{self.port}", status.stdout)
        self.assertIn("running", status.stdout)
        pid = int((self.runtime / "console" / "console.pid").read_text())
        os.kill(pid, 9)  # a crash
        for _ in range(50):
            try:
                os.kill(pid, 0)
                time.sleep(0.1)
            except ProcessLookupError:
                break
        self.assertIn("not running", self.cli("console", "status").stdout)
        self.assertEqual(self.cli("console", "ensure").returncode, 0)
        self.assertIn("running", self.cli("console", "status").stdout)
        self.assertEqual(self.cli("console", "stop").returncode, 0)
        self.assertIn("not running", self.cli("console", "status").stdout)

    def test_stop_stays_stopped_until_start(self):
        self.assertEqual(self.cli("console", "start").returncode, 0)
        stopped = self.cli("console", "stop")
        self.assertIn("stays stopped until `synedara console start`", stopped.stdout)
        self.assertEqual(self.cli("console", "ensure").returncode, 0)  # the per-minute check
        self.assertIn("not running", self.cli("console", "status").stdout)
        self.assertEqual(self.cli("console", "start").returncode, 0)
        self.assertIn("running at", self.cli("console", "status").stdout)
        pid = int((self.runtime / "console" / "console.pid").read_text())
        os.kill(pid, 9)  # a crash after a start: ensure brings it back
        for _ in range(50):
            try:
                os.kill(pid, 0)
                time.sleep(0.1)
            except ProcessLookupError:
                break
        self.cli("console", "ensure")
        self.assertIn("running at", self.cli("console", "status").stdout)

    def test_two_starts_at_once_both_succeed_with_one_console(self):
        starts = [subprocess.Popen([sys.executable, str(CLI), "--runtime-dir", str(self.runtime), "console", "start"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
        outcomes = [(s.wait(60), s.stderr.read()) for s in starts]
        self.assertEqual([code for code, _ in outcomes], [0, 0, 0], outcomes)
        self.assertIn("running at", self.cli("console", "status").stdout)

    def test_the_docker_environment_of_the_enabling_shell_is_restored_under_cron(self):
        from synedara_console import service
        install = Install(self.runtime)
        tools = Path(self.tmp.name) / "tools"
        tools.mkdir()
        (tools / "docker").write_text("#!/bin/sh\n")
        (tools / "docker").chmod(0o755)
        shell = {"PATH": str(tools), "DOCKER_HOST": "unix:///run/user/1000/docker.sock", "HOME": "/h"}
        with mock.patch.dict(os.environ, shell, clear=True):
            service.record_environment(install)
        record = self.runtime / "console" / "environment.json"
        self.assertEqual(stat.S_IMODE(os.stat(record).st_mode), 0o600)
        cron_path = str(Path(self.tmp.name) / "cron-bin")  # docker is not on cron's PATH here
        with mock.patch.dict(os.environ, {"PATH": cron_path, "HOME": "/h"}, clear=True):
            self.assertEqual(service.restore_environment(install), [])
            self.assertEqual(os.environ["DOCKER_HOST"], "unix:///run/user/1000/docker.sock")
            self.assertTrue(os.environ["PATH"].startswith(str(tools)))
        (tools / "docker").unlink()
        with mock.patch.dict(os.environ, {"PATH": "/nowhere", "HOME": "/h"}, clear=True):
            missing = service.restore_environment(install)
        self.assertTrue(any("docker" in m and "console enable" in m for m in missing), missing)

    def test_a_missing_runtime_directory_is_made_private(self):
        from synedara_console import auth
        runtime = Path(self.tmp.name) / "new-runtime"
        old = os.umask(0o022)
        try:
            auth.folder(Install(runtime))
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(runtime).st_mode), 0o700)

    def test_a_failed_restart_returns_to_the_settings_the_console_last_ran_on(self):
        import socket
        from synedara_cli import lifecycle
        from synedara_cli.util import SynedaraError, read_env
        self.assertEqual(self.cli("console", "start").returncode, 0)  # on A
        install = Install(self.runtime)
        record = self.runtime / "console" / "started-on.json"
        self.assertEqual(stat.S_IMODE(os.stat(record).st_mode), 0o600)
        self.assertEqual(sorted(json.loads(record.read_text())), sorted(CONSOLE_KEYS))  # those keys only
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            taken = str(busy.getsockname()[1])
            # B saved by a configure that failed before the restart: the next run finds B as its own
            write_env(self.runtime / "settings.env", {**install.own_settings(), "SYNEDARA_CONSOLE_PORT": taken,
                                                      "SYNEDARA_CONSOLE_TLS_CERT": str(self.runtime / "b.pem"),
                                                      "SYNEDARA_LAN_URL": "http://memory.synedara.test"})
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SynedaraError) as raised:
                lifecycle.restart_console(install, install.own_settings())
        self.assertIn(taken, str(raised.exception))  # B's failure is named
        self.assertIn("previous Console settings are back", str(raised.exception))
        own = read_env(self.runtime / "settings.env")
        self.assertEqual(own["SYNEDARA_CONSOLE_PORT"], str(self.port))
        self.assertNotIn("SYNEDARA_CONSOLE_TLS", own)  # listened with its default: not made the install's own
        self.assertNotIn("SYNEDARA_CONSOLE_TLS_CERT", own)  # B's, which A did not have
        self.assertEqual(own["SYNEDARA_LAN_URL"], "http://memory.synedara.test")  # the run's other settings kept
        self.assertIn(f"running at http://127.0.0.1:{self.port}", self.cli("console", "status").stdout)

    def test_the_record_gives_only_console_settings_and_a_failed_write_leaves_none(self):
        from synedara_console import service
        install = Install(self.runtime)
        record = self.runtime / "console" / "started-on.json"
        record.parent.mkdir(mode=0o700)
        record.write_text(json.dumps({"SYNEDARA_CONSOLE_PORT": "8799", "SYNEDARA_LAN_PORT": "1",
                                      "SYNEDARA_CONSOLE_TLS": ["on"]}))
        self.assertEqual(service.started_on(install), {"SYNEDARA_CONSOLE_PORT": "8799"})
        log = mock.Mock()
        with mock.patch.object(service, "write_text_atomic", side_effect=OSError("disk full")):
            service.remember(install, {"SYNEDARA_CONSOLE_PORT": "8800"}, log)  # the Console keeps serving
        self.assertIn("disk full", str(log.warning.call_args))
        self.assertIsNone(service.started_on(install))  # never the older record

    def test_start_reports_a_port_in_use(self):
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", self.port))
            s.listen()
            done = self.cli("console", "start")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(str(self.port), done.stderr)

    def test_enable_and_disable_touch_only_their_lines(self):
        from synedara_cli.main import main
        tab = {"text": "0 1 * * * other-job\n"}
        runner = FakeRunner()
        runner.on(lambda a: a == ["crontab", "-l"], lambda a, k: result(stdout=tab["text"]))
        runner.on(lambda a: a == ["crontab", "-"], lambda a, k: (tab.update(text=k["input_text"]), result())[1])
        tools = Path(self.tmp.name) / "tools"
        tools.mkdir()
        (tools / "docker").write_text("#!/bin/sh\n")
        (tools / "docker").chmod(0o755)
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.dict(os.environ, {"PATH": str(tools), "DOCKER_HOST": "tcp://docker.test:2375"}):
            self.assertEqual(main(["--runtime-dir", str(self.runtime), "console", "enable"], runner=runner), 0)
        recorded = json.loads((self.runtime / "console" / "environment.json").read_text())
        self.assertEqual((recorded["PATH"], recorded["DOCKER_HOST"]), (str(tools), "tcp://docker.test:2375"))
        lines = tab["text"].splitlines()
        self.assertEqual(lines[0], "0 1 * * * other-job")
        ours = [line for line in lines if line.endswith(f"# synedara-console {self.runtime}")]
        self.assertEqual(len(ours), 2)
        self.assertTrue(ours[0].startswith("@reboot ") and ours[0].count(" console ensure ") == 1)  # honours a stop
        self.assertTrue(ours[1].startswith("* * * * * ") and " console ensure " in ours[1])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--runtime-dir", str(self.runtime), "console", "enable"], runner=runner), 0)
        self.assertEqual(len([l for l in tab["text"].splitlines() if "synedara-console" in l]), 2)  # idempotent
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--runtime-dir", str(self.runtime), "console", "disable"], runner=runner), 0)
        self.assertEqual(tab["text"], "0 1 * * * other-job\n")


if __name__ == "__main__":
    unittest.main()


from .test_cli_lifecycle import InstallHarness, run_cli  # noqa: E402  (the install harness, after the classes above)


class InstallWiringTest(InstallHarness):
    def test_install_starts_the_console_and_uninstall_removes_it(self):
        code, out, err = self.install()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.console["enable"].call_count, 1)
        self.assertEqual(self.console["start"].call_count, 1)
        self.assertEqual(self.order, ["start", "enable"])  # the per-minute check exists only once it runs
        code_line = re.search(r"/setup with this one-time code.*\n  ([A-Z0-9-]{23})", out)
        self.assertIsNotNone(code_line, out)
        self.assertTrue(auth.Accounts(Install(self.runtime)).use_setup_code(code_line.group(1)))
        with mock.patch("synedara_console.service.disable") as disable, \
                mock.patch("synedara_console.service.stop") as stop:
            code, out, err = run_cli(["--runtime-dir", str(self.runtime), "uninstall", "--yes"], self.runner)
        self.assertEqual(code, 0, err)
        self.assertEqual((disable.call_count, stop.call_count), (1, 1))

    def test_a_console_that_does_not_start_is_reported(self):
        self.console["start"].side_effect = server.SynedaraError("cannot listen on 0.0.0.0:8754")
        code, out, err = self.install()
        self.assertEqual(code, 1)
        self.assertIn("the install is complete, but the Synedara Console did not start", err)
