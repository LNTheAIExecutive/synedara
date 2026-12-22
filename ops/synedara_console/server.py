"""The Console's HTTP service (guide Phase 7.0, 7.2): its own LAN listener, plain HTTP or HTTPS, the admin
login with sessions, CSRF tokens and throttling, jobs and the change log. Standard library only."""
import collections
import hmac
import ipaddress
import json
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from synedara_cli import banks as bankfile, core
from synedara_cli.util import SynedaraError
from . import (access_page, ai_page, auth, backups_page, bank_data_page, banks_page, engine_facts, health_page, jobs,
               llm_entries, machines_page, pages, rules_page, settings_page, uploads, wizard)

STATIC = Path(__file__).with_name("static")
STATIC_TYPES = {".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".svg": "image/svg+xml", ".ico": "image/x-icon"}
SESSION_IDLE_SECONDS = 30 * 60
MAX_FORM_BYTES = 1024 * 1024
# multipart/form-data only on these routes, read after the session check, at most this many bytes in all
UPLOAD_ROUTES = ((re.compile(r"^/banks/data/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/(import|documents)$"), 1),
                 (re.compile(r"^/backups/(upload)$"), 1))
UPLOAD_LIMITS = {"import": 4 * 1024 ** 3, "documents": 32 * 1024 ** 2, "upload": 4 * 1024 ** 3}


def upload_kind(path):
    """The kind of upload a path takes (its limit's key), or None: multipart is taken nowhere else."""
    for pattern, group in UPLOAD_ROUTES:
        match = pattern.match(path)
        if match:
            return match.group(group)
    return None
FREE_SPACE_MARGIN = 256 * 1024 ** 2
SOCKET_TIMEOUT_SECONDS = 30
MAX_CONNECTIONS = 64
MAX_PASSWORD_CHECKS = 2  # PBKDF2 at once: a burst of sign-ins costs CPU, never more
MAX_PRE_TOKENS = 10000
MAX_PRE_TOKENS_PER_ADDRESS = 20
COOKIE = "synedara_console"
CHANGES_SHOWN = 500
HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
           "Referrer-Policy": "no-referrer",
           "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'"}


def clock():
    return time.monotonic()


def console_log(install):
    """<runtime>/logs/console.log: starts, sign-ins, failures; never a password, code or token."""
    logger = logging.getLogger(f"synedara.console.{install.runtime}")
    if not logger.handlers:
        logs = install.runtime / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(logs / "console.log", maxBytes=1024 * 1024, backupCount=5)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def allowed_names(settings):
    """Host names the Console answers to (DNS rebinding): this host's names, localhost, and the host of
    SYNEDARA_LAN_URL. An IP address is always accepted, because a rebinding page cannot send one."""
    names = {"localhost", socket.gethostname().lower(), socket.getfqdn().lower()}
    return names | lan_names(settings)


def lan_names(settings, wizard_values=None):
    """The host of SYNEDARA_LAN_URL, and while the wizard runs the address saved in its first step."""
    names = set()
    for url in (settings.get("SYNEDARA_LAN_URL"), (wizard_values or {}).get("lan_url")):
        host = urllib.parse.urlsplit(url or "").hostname
        if host:
            names.add(host.lower())
    return names


class Sessions:
    """Sessions in memory: token -> {user, csrf, seen, epoch}. A restart or a reset (epoch) ends them all."""

    def __init__(self, accounts):
        self.accounts = accounts
        self.lock = threading.Lock()
        self.items = {}

    def new(self, user):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.lock:
            self.prune()
            self.items[token] = {"user": user, "csrf": csrf, "seen": clock(), "epoch": self.accounts.epoch()}
        return token

    def prune(self):
        for token in [t for t, s in self.items.items() if clock() - s["seen"] > SESSION_IDLE_SECONDS]:
            del self.items[token]

    def get(self, token):
        epoch = self.accounts.epoch()
        with self.lock:
            session = self.items.get(token or "")
            if session is None:
                return None
            if clock() - session["seen"] > SESSION_IDLE_SECONDS or session["epoch"] != epoch:
                del self.items[token]
                return None
            session["seen"] = clock()
            return session

    def end(self, token):
        with self.lock:
            self.items.pop(token or "", None)


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, install, settings, context=None):
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        self.install, self.settings, self.context = install, settings, context
        self.accounts = auth.Accounts(install)
        self.sessions = Sessions(self.accounts)
        self.throttle = auth.Throttle(auth.MAX_BAD_LOGINS)
        self.enrolling = threading.Lock()
        self.setup_throttle = auth.Throttle(auth.MAX_BAD_LOGINS)
        self.checks = threading.BoundedSemaphore(MAX_PASSWORD_CHECKS)
        self.connections = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.names = allowed_names(settings)
        # Pages without a session (setup, login) carry a CSRF token tied to a pre-session cookie; the oldest
        # are dropped first, so a flood never empties the forms people have open.
        self.pre = collections.OrderedDict()
        self.pre_lock = threading.Lock()
        self.log = console_log(install)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.log.warning("connection from %s refused: %d connections open", client_address[0], MAX_CONNECTIONS)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def finish_request(self, request, client_address):
        """TLS is set up in the request's own thread, so a slow client never holds up the others; every socket
        has a timeout, so an idle one never holds a thread."""
        try:
            request.settimeout(SOCKET_TIMEOUT_SECONDS)
            if self.context is None:
                return super().finish_request(request, client_address)
            secure = self.context.wrap_socket(request, server_side=True)
            try:
                super().finish_request(secure, client_address)
            finally:
                secure.close()
        finally:
            self.connections.release()

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        self.log.warning("connection from %s failed: %s: %s", client_address[0], type(error).__name__, error)


def tls_context(settings):
    """The operator's certificate and key, checked as a pair; a clear error otherwise (guide 7.0)."""
    cert, key = settings.get("SYNEDARA_CONSOLE_TLS_CERT"), settings.get("SYNEDARA_CONSOLE_TLS_KEY")
    for name, path in (("SYNEDARA_CONSOLE_TLS_CERT", cert), ("SYNEDARA_CONSOLE_TLS_KEY", key)):
        if not path or not Path(path).is_file() or not os.access(path, os.R_OK):
            raise SynedaraError(f"SYNEDARA_CONSOLE_TLS=on, but {name} ({path or 'not set'}) is not a readable file")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.load_cert_chain(cert, key)
    except ssl.SSLError as e:
        raise SynedaraError(f"SYNEDARA_CONSOLE_TLS_CERT and SYNEDARA_CONSOLE_TLS_KEY do not match or cannot be read "
                            f"({e.reason or e})")
    except OSError as e:
        raise SynedaraError(f"cannot read the Console's certificate or key: {e}")
    return context


def make_server(install, bind=None, port=None):
    settings = install.settings()
    context = tls_context(settings) if settings.get("SYNEDARA_CONSOLE_TLS") == "on" else None
    bind = settings.get("SYNEDARA_CONSOLE_BIND", "0.0.0.0") if bind is None else bind
    port = int(settings.get("SYNEDARA_CONSOLE_PORT", 8754) if port is None else port)
    try:
        server = ConsoleServer((bind, port), install, settings, context)
    except OSError as e:
        raise SynedaraError(f"the Synedara Console cannot listen on {bind}:{port}: {e}")
    for draft in (ai_page.DRAFT, wizard.DRAFT):  # credentials typed and abandoned are not kept
        llm_entries.Draft(install, draft).sweep()
    return server


def record(install, user, action, target, address):
    """A Console change of its own (the account) in the change log, as operations record theirs."""
    core.log_change(install, {"time": core.now(), "user": user, "source": "console", "action": action, "options": [],
                              "target": [target], "outcome": "ok", "exit_code": 0, "changed": ["console/admin.json"],
                              "address": address})


class Handler(BaseHTTPRequestHandler):
    server_version = "SynedaraConsole"
    sys_version = ""
    timeout = SOCKET_TIMEOUT_SECONDS

    def log_message(self, *args):
        pass  # requests are not logged; sign-ins and failures are (console.log)

    # --- responses --------------------------------------------------------------------
    def discard_upload(self):
        """An upload no job took over is deleted before any answer goes out."""
        if getattr(self, "upload_dir", None) is not None and not self.upload_kept:
            shutil.rmtree(self.upload_dir, ignore_errors=True)
            self.upload_dir = None

    def send(self, status, body, content_type="text/html; charset=utf-8", headers=None):
        self.discard_upload()
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        for key, value in {**HEADERS, **(headers or {})}.items():
            self.send_header(key, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_file(self, path):
        """A file as a download, streamed."""
        name = "".join(c for c in path.name if c.isalnum() or c in "._-") or "download"
        self.send_response(200)
        for key, value in HEADERS.items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Content-Length", str(path.stat().st_size))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 64 * 1024)
        self.server.log.info("download %s", path.name)

    def redirect(self, location, headers=None):
        self.send(303, "", headers={"Location": location, **(headers or {})})

    def cookie(self, name, value, max_age=None):
        parts = [f"{name}={value}", "HttpOnly", "SameSite=Strict", "Path=/"]
        if self.server.context is not None:
            parts.append("Secure")
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        return "; ".join(parts)

    def cookies(self):
        found = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            found[name] = value
        return found

    def form(self):
        raw_length = self.headers.get("Content-Length") or "0"
        if not raw_length.isdigit() or int(raw_length) > MAX_FORM_BYTES:
            raise ValueError("a form needs a Content-Length of 0 to 1 MiB")
        raw = self.rfile.read(int(raw_length)).decode("ascii")  # percent-encoded; UnicodeDecodeError otherwise
        # Browsers send text areas with CRLF line ends; the files Synedara writes use LF, so an unchanged form
        # must read back unchanged. A value that is not UTF-8 is refused, never replaced.
        fields = urllib.parse.parse_qs(raw, keep_blank_values=True, errors="strict")
        return {k: v[-1].replace("\r\n", "\n") for k, v in fields.items()}

    def host_allowed(self):
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            host = host[1:].split("]")[0]
        elif host.count(":") == 1:
            host = host.split(":")[0]
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return host in self.accepted_names()

    def accepted_names(self):
        """Read on each request, so a LAN address saved in the wizard or on a page counts at once."""
        install = self.server.install
        try:
            settings = install.settings() if install.exists() else {}
            values = wizard.Store(install).values() if wizard.active(install) else {}
        except SynedaraError as e:  # an unreadable file: the names known at start still count
            self.server.log.warning("host names: %s", e)
            settings, values = {}, {}
        return self.server.names | lan_names(settings, values)

    # --- pre-session CSRF (setup, login) ------------------------------------------------
    def pre_token(self):
        """The pre-session cookie and its CSRF token. Each address keeps at most MAX_PRE_TOKENS_PER_ADDRESS (its
        own oldest go first), so a flood from one address never pushes out the forms others have open."""
        cookie = self.cookies().get(f"{COOKIE}_pre")
        address = self.client_address[0]
        with self.server.pre_lock:
            pre = self.server.pre
            if cookie and cookie in pre:
                pre.move_to_end(cookie)
                return cookie, pre[cookie][1], None
            cookie, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            own = [c for c, (a, _) in pre.items() if a == address]
            for old in own[:max(0, len(own) - MAX_PRE_TOKENS_PER_ADDRESS + 1)]:
                del pre[old]
            while len(pre) >= MAX_PRE_TOKENS:
                pre.popitem(last=False)
            pre[cookie] = (address, token)
        return cookie, token, self.cookie(f"{COOKIE}_pre", cookie)

    def pre_valid(self, form):
        cookie = self.cookies().get(f"{COOKIE}_pre")
        with self.server.pre_lock:
            wanted = self.server.pre.get(cookie or "", (None, ""))[1]
        return bool(wanted) and hmac.compare_digest(wanted.encode(), form.get("csrf", "").encode())

    # --- routing ----------------------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            if not self.host_allowed():
                return self.refuse_host()
            self.route("GET", None)
        except Exception as e:  # every failure is shown and logged, never a dropped connection
            self.fail(e)

    def do_POST(self):
        if not self.host_allowed():
            return self.refuse_host()
        self.upload_pending = self.upload_dir = None
        self.upload_files, self.upload_kept = {}, False
        if (self.headers.get("Content-Type") or "").lower().startswith("multipart/form-data"):
            kind = upload_kind(urllib.parse.urlsplit(self.path).path)
            length = self.headers.get("Content-Length") or ""
            self.close_connection = True  # until the whole body has been read
            if kind is None:
                return self.send(415, pages.message_page("Refused", "This page takes no file uploads."))
            if not length.isdigit() or int(length) > UPLOAD_LIMITS[kind]:
                return self.send(413, pages.message_page(
                    "Refused", f"The upload is too large (at most {UPLOAD_LIMITS[kind] // 1024 ** 2} MiB) "
                               "or has no valid length."))
            self.upload_pending = int(length)
            form = None
        else:
            try:
                form = self.form()
            except UnicodeDecodeError:
                return self.send(400, pages.message_page("Refused", "The form is not UTF-8 text."))
            except ValueError:
                self.close_connection = True
                return self.send(413, pages.message_page("Refused", "The form is too large or has no valid length."))
        try:
            self.route("POST", form)
        except Exception as e:
            self.fail(e)
        finally:
            self.discard_upload()

    def read_upload(self, user, csrf):
        """The pending multipart body into a new folder under console/: (fields, None) or (None, refusal sent)."""
        install = self.server.install
        free = shutil.disk_usage(install.runtime).free
        if free < self.upload_pending + FREE_SPACE_MARGIN:
            self.server.log.warning("upload of %d bytes refused: %d bytes free", self.upload_pending, free)
            return None, self.send(507, pages.message_page("Refused", "There is not enough free disk space for this "
                                                                      "upload.", user=user, csrf=csrf))
        self.upload_dir = bank_data_page.upload_folder(install)
        try:  # each document's own limit is checked at its field (bank_data_page.check_documents)
            fields, self.upload_files = uploads.read(self.rfile, self.upload_pending, self.headers.get("Content-Type"),
                                                     self.upload_dir, max_file_bytes=self.upload_pending)
        except uploads.UploadError as e:
            self.server.log.warning("upload refused from %s: %s", self.client_address[0], e)
            return None, self.send(400, pages.message_page("Refused", f"The upload was refused: {e}.", user=user,
                                                           csrf=csrf))
        return fields, None  # the connection still closes: one upload per connection

    def refuse_host(self):
        self.server.log.warning("refused a request for host %r from %s", self.headers.get("Host"),
                                self.client_address[0])
        self.send(421, pages.message_page("Unknown address", "Open the Console by this server's IP address or one of "
                                                             "these names: " + ", ".join(sorted(self.accepted_names()))
                                          + "."))

    def fail(self, error):
        """The details go to the log only; the page says that something failed and where to look."""
        self.server.log.error("request %s %s failed: %s: %s", self.command, self.path.split("?")[0],
                              type(error).__name__, error)
        try:
            self.send(500, pages.message_page("Something went wrong", "The request failed. The details are in "
                                                                      "<runtime>/logs/console.log on the server."))
        except OSError:
            pass  # the client is gone; the failure itself is in the log (above)

    def route(self, method, form):
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        if path.startswith("/static/") and method == "GET":
            return self.static(path[len("/static/"):])
        accounts = self.server.accounts
        if path == "/setup":
            return self.setup_account(method, form)
        if not accounts.exists():
            return self.redirect("/setup")
        if path == "/login":
            return self.login(method, form)
        session_token = self.cookies().get(COOKIE)
        session = self.server.sessions.get(session_token)
        if session is None:
            return self.redirect("/login")
        if self.command == "POST" and getattr(self, "upload_pending", None) is not None:
            form, refused = self.read_upload(session["user"], session["csrf"])
            if form is None:
                return refused
        if method == "POST" and not hmac.compare_digest(session["csrf"].encode(), (form or {}).get("csrf", "").encode()):
            self.server.log.warning("refused a change without a valid CSRF token from %s", self.client_address[0])
            return self.send(403, pages.message_page("Refused", "This form has expired. Open the page again.",
                                                     user=session["user"], csrf=session["csrf"]))
        user, csrf = session["user"], session["csrf"]
        if path == "/logout" and method == "POST":
            self.server.sessions.end(session_token)
            self.server.log.info("signed out: %s from %s", user, self.client_address[0])
            return self.redirect("/login", {"Set-Cookie": self.cookie(COOKIE, "", max_age=0)})
        install = self.server.install
        if path == banks_page.EXAMPLE_PATH and method == "GET":
            return self.send_file(bankfile.EXAMPLE)
        if wizard.active(install) and not (path.startswith(("/wizard/", "/jobs")) or path == "/changes"):
            return self.redirect("/wizard/address")  # a bare install is set up by the wizard first (guide 7.3)
        if path == "/" and method == "GET":
            return self.send(200, health_page.page(user, csrf, install))
        if path.startswith("/health/") and method == "POST":
            return self.health(path[len("/health/"):], form, user, csrf)
        if path.startswith("/wizard/"):
            return self.wizard(path[len("/wizard/"):], method, form, user, csrf)
        if path in ("/ai", "/ai/apply", "/ai/cancel", "/ai/test", "/ai/providers"):
            return self.ai(path, method, form, user, csrf)
        if path == "/rules":
            return self.rules(method, form, user, csrf)
        if path in ("/settings", "/settings/apply"):
            return self.advanced(path, method, form, user, csrf)
        if path == "/backups" or path.startswith("/backups/"):
            return self.backups(path.strip("/").split("/")[1:], method, form, user, csrf)
        if path == "/machines" or path.startswith("/machines/"):
            return self.machines(path.strip("/").split("/")[1:], method, form, user, csrf)
        if path in ("/access", "/access/password", "/access/admin-key", "/access/client-keys"):
            return self.access(path, method, form, user, csrf)
        if path == "/banks" or path.startswith("/banks/"):
            return self.banks(path[len("/banks"):].strip("/").split("/"), method, form, user, csrf)
        if path == "/jobs" and method == "GET":
            return self.send(200, pages.jobs_page(user, csrf, jobs.recent(self.server.install)))
        if path == "/jobs" and method == "POST":
            return self.start_job(user, csrf, form)
        parts = path.strip("/").split("/")
        if parts[0] == "jobs" and len(parts) in (2, 3) and method == "GET":
            after = urllib.parse.parse_qs(url.query).get("after", ["0"])[0]
            try:
                after = max(0, int(after, 10)) if after.isascii() else 0
            except ValueError:
                after = 0
            job = jobs.status(self.server.install, parts[1], after)
            if job is None:
                return self.send(404, pages.message_page("Not found", "There is no such job.", user=user, csrf=csrf))
            if len(parts) == 3 and parts[2] == "events":
                return self.send(200, json.dumps({"status": job["status"], "count": job["count"],
                                                  "events": job["events"], "result": job["result"]}),
                                 "application/json")
            if len(parts) == 2:
                return self.send(200, pages.job_page(user, csrf, job, bank_data_page.downloads(install, job),
                                                     banks_page.review_of_job(install, job["id"]),
                                                     banks_page.APPLY_NOTE))
        if parts[0] == "jobs" and len(parts) == 4 and parts[2] == "files" and method == "GET":
            target = bank_data_page.downloadable(install, jobs.status(install, parts[1]), parts[3])
            if target is None:
                return self.send(404, pages.message_page("Not found", "There is no such file (it may have been "
                                                                      "removed).", user=user, csrf=csrf))
            return self.send_file(target)
        if path == "/changes" and method == "GET":
            return self.send(200, pages.changes_page(user, csrf, self.changes()))
        return self.send(404, pages.message_page("Not found", "There is no such page.", user=user, csrf=csrf))

    # --- pages --------------------------------------------------------------------------
    def static(self, name):
        target = (STATIC / name).resolve()
        if target.parent != STATIC.resolve() or target.suffix not in STATIC_TYPES or not target.is_file():
            return self.send(404, pages.message_page("Not found", "There is no such file."))
        return self.send(200, target.read_bytes(), STATIC_TYPES[target.suffix],
                         headers={"Cache-Control": "no-cache"})

    def wizard(self, step, method, form, user, csrf):
        """The setup wizard (guide 7.3), only while the install is bare."""
        install = self.server.install
        if not wizard.active(install):
            return self.redirect("/")
        store = wizard.Store(install)
        if step in ("ai/test", "ai/providers") and method == "POST":
            try:
                (wizard.test_connection if step == "ai/test" else wizard.load_providers)(store, user)
            except SynedaraError as e:
                return self.send(400, wizard.page("ai", user, csrf, store, errors={"provider": str(e)}))
            return self.redirect("/wizard/ai")  # its progress and outcome show on the step
        if step not in wizard.NAMES:
            return self.send(404, pages.message_page("Not found", "There is no such step.", user=user, csrf=csrf))
        if method == "GET":
            return self.send(200, wizard.page(step, user, csrf, store))
        if step == "summary":
            running = wizard.running_apply(install)
            if running:  # a second Install click: the install already runs
                return self.redirect(f"/jobs/{running}")
            missing = [s for s in wizard.NAMES[:-1] if s not in store.values().get("done", [])]
            if missing:
                return self.send(400, wizard.page(step, user, csrf, store,
                                                  errors={"summary": "Complete every step first."}))
            if wizard.summary_problems(store):
                return self.send(400, wizard.page(step, user, csrf, store,
                                                  errors={"summary": "Correct the steps listed below first."}))
            job_id = wizard.apply(store, user)
            self.server.log.info("setup applied by %s as job %s", user, job_id)
            return self.redirect(f"/jobs/{job_id}")
        action = form.get("action", "save")
        if step == "ai" and action != "save":  # Fetch models, Add or Remove: the same step again, nothing saved
            try:
                shown, errors = llm_entries.rework(form, action, wizard.context(store, form))
            except SynedaraError as e:
                shown, errors = form, {"ai": str(e)}
            self.log_fetch(action, shown, errors, user)
            shown = {k: v for k, v in shown.items() if not k.endswith(("api_key", "codex_auth", "csrf"))}
            return self.send(400 if errors else 200, wizard.page("ai", user, csrf, store, errors=errors,
                                                                 values={"ai": shown.get("ai", "off"),
                                                                         "form_typed": shown}))
        location, shown = wizard.save_step(step, form, store)
        if shown:
            values, errors = shown
            return self.send(400, wizard.page(step, user, csrf, store, errors=errors, values=values))
        return self.redirect(location)

    def ai(self, path, method, form, user, csrf):
        """The AI and models page (guide 7.4)."""
        install = self.server.install
        if method == "GET" and path == "/ai":
            return self.send(200, ai_page.page(user, csrf, install))
        if method != "POST":
            return self.send(404, pages.message_page("Not found", "There is no such page.", user=user, csrf=csrf))
        try:
            if path == "/ai/test":
                ai_page.test(install, user)
                return self.redirect("/ai")  # its progress and outcome show on the page
            if path == "/ai/providers":
                engine_facts.load_providers(install, user)
                return self.redirect("/ai")
            if path == "/ai/apply":
                return self.redirect(f"/jobs/{ai_page.apply(install, user, form.get('pending', ''))}")
            if path == "/ai/cancel":
                ai_page.cancel(install)
                return self.redirect("/ai")
        except SynedaraError as e:
            return self.send(400, ai_page.page(user, csrf, install, errors={"ai": str(e)}))
        action = form.get("action", "preview")
        if action != "preview":  # Fetch models, Add or Remove: the same page again, nothing saved
            return self.ai_rework(install, form, action, user, csrf)
        plan, values, errors = ai_page.check(form, install)
        if errors:
            return self.send(400, ai_page.page(user, csrf, install, errors=errors, values=values))
        if not plan["lines"]:
            return self.send(200, pages.message_page("AI and models", "No changes: the form matches the current "
                                                                       "configuration.", user=user, csrf=csrf))
        pending_id = ai_page.save_pending(install, plan)
        return self.send(200, pages.confirm_page(user, csrf, "AI and models: apply this change?", plan["lines"],
                                                 {}, [], action="/ai/apply", fields={"pending": pending_id},
                                                 cancel="/ai/cancel"))

    def ai_rework(self, install, form, action, user, csrf):
        try:
            shown, errors = llm_entries.rework(form, action, ai_page.context(install, form))
        except SynedaraError as e:
            shown, errors = form, {"ai": str(e)}
        self.log_fetch(action, shown, errors, user)
        shown.pop("csrf", None)
        return self.send(400 if errors else 200, ai_page.page(user, csrf, install, errors=errors, values=shown))

    def log_fetch(self, action, form, errors, user):
        if action.startswith("fetch:"):
            entry_id = action.partition(":")[2]
            provider = form.get(llm_entries.name(entry_id, "provider"), "")
            problem = errors.get(llm_entries.name(entry_id, "model"))
            if problem:
                self.server.log.warning("model list of %s for %s not fetched by %s: %s", provider,
                                        llm_entries.label(entry_id), user, problem)
            else:
                self.server.log.info("model list of %s for %s fetched by %s", provider, llm_entries.label(entry_id),
                                     user)

    def banks(self, parts, method, form, user, csrf):
        """The Banks page (guide 7.5): an engine that cannot be reached is said on the page, not only in the log."""
        try:
            return self.banks_route(parts, method, form, user, csrf)
        except SynedaraError as e:
            self.server.log.warning("banks page %s: %s", "/".join(parts), e)
            return self.send(503, pages.message_page(
                "Banks", f"This could not be done (is the engine running?): {e}", user=user, csrf=csrf))

    def banks_route(self, parts, method, form, user, csrf):
        """/banks, /banks/new, /banks/review/<id>[/apply], /banks/edit/<id>[/action]."""
        install = self.server.install

        def not_found(text):
            return self.send(404, pages.message_page("Not found", text, user=user, csrf=csrf))

        if parts == [""]:
            return self.send(200, banks_page.list_page(user, csrf, install)) if method == "GET" else not_found(
                "There is no such page.")
        if parts == ["new"]:
            if method == "GET":
                return self.send(200, banks_page.add_page(user, csrf, install))
            digest = bankfile.file_digest(install.banks_file)  # before the candidate is built from it
            banks, bank_id, values, errors = banks_page.check_add(form, install)
            if errors:
                return self.send(400, banks_page.add_page(user, csrf, install, values, errors))
            return self.redirect(f"/banks/review/{banks_page.start_review(install, user, digest, banks)}")
        if parts[0] == "review" and len(parts) == 2 and method == "GET":
            status, html = banks_page.review_page(user, csrf, install, parts[1])
            return self.send(status, html)
        if parts[0] == "review" and len(parts) == 3 and parts[2] == "apply" and method == "POST":
            try:
                job_id = banks_page.apply_review(install, user, parts[1])
            except SynedaraError as e:
                return self.send(400, pages.message_page("Not applied", str(e), user=user, csrf=csrf))
            return self.redirect(f"/jobs/{job_id}")
        if parts[0] == "data" and len(parts) in (2, 3) and parts[1] in {b["id"] for b in install.banks()}:
            return self.bank_data(parts[1], parts[2] if len(parts) == 3 else "", method, form, user, csrf)
        if parts[0] != "edit" or len(parts) < 2 or parts[1] not in {b["id"] for b in install.banks()}:
            return not_found("There is no such bank on the list.")
        bank_id, action = parts[1], parts[2:]
        if not action:
            if method == "GET":
                return self.send(200, banks_page.editor_page(user, csrf, install, bank_id))
            digest = bankfile.file_digest(install.banks_file)  # before the candidate is built from it
            banks, prune, new_secrets, values, errors = banks_page.check_edit(form, install, bank_id)
            if errors:
                return self.send(400, banks_page.editor_page(user, csrf, install, bank_id, errors, values))
            review_id = banks_page.start_review(install, user, digest, banks, prune, new_secrets)
            return self.redirect(f"/banks/review/{review_id}")
        if method != "POST":
            return not_found("There is no such page.")
        if action in (["unlist"], ["unlist", "apply"]):
            problem = banks_page.default_bank_problem(install, bank_id)
            if problem:
                return self.send(400, pages.message_page("Not removed", problem, user=user, csrf=csrf))
            if action == ["unlist"]:
                return self.send(200, pages.confirm_page(
                    user, csrf, f"Remove {bank_id} from the list?",
                    [f"bank {bank_id}: removed from the list; it keeps its data, which nothing can write any more"],
                    {}, [], action=f"/banks/edit/{bank_id}/unlist/apply"))
            job_id = jobs.start(install, {"command": ["configure"], "options": {"remove_bank": [bank_id]}}, user=user)
            return self.redirect(f"/jobs/{job_id}")
        if action == ["delete"]:
            if form.get("confirm_id", "") != bank_id:
                return self.send(400, banks_page.editor_page(user, csrf, install, bank_id, {
                    "confirm_id": f"Deleting {bank_id} destroys ALL its memories. Type its id exactly to confirm."}))
            job_id = jobs.start(install, {"command": ["bank", "delete"], "options": {
                "bank_id": bank_id, "confirm_id": bank_id}, "confirm": ["bank-delete"]}, user=user)
            return self.redirect(f"/jobs/{job_id}")
        if action == ["keep"]:
            return self.send(200, banks_page.keep_page(user, csrf, install, bank_id))
        if action == ["revert"]:
            digest = bankfile.file_digest(install.banks_file)
            review_id = banks_page.start_review(install, user, digest, install.banks(), [bank_id])
            return self.redirect(f"/banks/review/{review_id}")
        return not_found("There is no such action.")

    def health(self, action, form, user, csrf):
        """The home page's actions (guide 7.10)."""
        install = self.server.install
        if action in ("run-check", "run-guard"):
            job_id = health_page.run(install, user, action[len("run-"):])
            self.server.log.info("%s started by %s as job %s", action[len("run-"):], user, job_id)
            return self.redirect(f"/jobs/{job_id}")
        if action == "accept":
            job_id = health_page.accept(install, user, form)
            self.server.log.info("bank differences accepted by %s as job %s", user, job_id)
            return self.redirect(f"/jobs/{job_id}")
        if action == "schedule":
            changed, values, errors = health_page.save_schedule(install, user, form)
            if errors:
                return self.send(400, health_page.page(user, csrf, install, values, errors))
            return self.send(200, health_page.confirm_schedule(user, csrf, changed))
        if action in ("schedule-on", "schedule-off"):
            return self.send(200, health_page.confirm_schedule_switch(user, csrf, action == "schedule-on"))
        if action in ("stop", "start"):
            return self.send(200, health_page.confirm_stack(user, csrf, action))
        if action == "slack":
            job_id, errors = health_page.save_webhook(install, user, form)
            if errors:
                return self.send(400, health_page.page(user, csrf, install, errors=errors))
            self.server.log.info("Slack webhook saved by %s as job %s", user, job_id)
            return self.redirect(f"/jobs/{job_id}")
        if action == "slack-remove":
            return self.send(200, health_page.confirm_webhook_removal(user, csrf))
        if action == "slack-test":
            job_id = jobs.start(install, {"command": ["alerts", "test"], "options": {}}, user=user)
            self.server.log.info("Slack test message started by %s as job %s", user, job_id)
            return self.redirect(f"/jobs/{job_id}")
        return self.send(404, pages.message_page("Not found", "There is no such action.", user=user, csrf=csrf))

    def advanced(self, path, method, form, user, csrf):
        """The Advanced settings page (guide 7.12)."""
        install = self.server.install
        if path == "/settings" and method == "GET":
            return self.send(200, settings_page.page(user, csrf, install))
        if method != "POST":
            return self.send(404, pages.message_page("Not found", "There is no such page.", user=user, csrf=csrf))
        if path == "/settings/apply":
            try:
                job_id = settings_page.apply(install, user, form.get("pending", ""))
            except SynedaraError as e:
                return self.send(400, pages.message_page("Not applied", str(e), user=user, csrf=csrf))
            self.server.log.info("advanced settings applied by %s as job %s", user, job_id)
            return self.redirect(f"/jobs/{job_id}")
        plan, values, errors = settings_page.check(install, form)
        if errors:
            return self.send(400, settings_page.page(user, csrf, install, values, errors))
        pending = settings_page.save_pending(install, plan)
        return self.send(200, settings_page.confirm(user, csrf, install, plan, pending))

    def backups(self, parts, method, form, user, csrf):
        """The Backups page (guide 7.11)."""
        install = self.server.install
        if parts == [] and method == "GET":
            return self.send(200, backups_page.page(user, csrf, install))
        if len(parts) == 2 and parts[0] == "restore" and method == "GET" and jobs.JOB_ID.match(parts[1]):
            status, html = backups_page.restore_status(user, csrf, install, parts[1])
            return self.send(status, html)
        if method != "POST":
            return self.send(404, pages.message_page("Not found", "There is no such page.", user=user, csrf=csrf))
        action = "/".join(parts)
        if action == "backup":
            if form.get("kind") == "cold":
                return self.send(200, backups_page.confirm_cold(user, csrf))
            return self.redirect(f"/jobs/{backups_page.backup(install, user)}")
        if action == "restore":
            source = backups_page.listed_source(install, form.get("source", ""))
            if source is None:
                return self.send(400, backups_page.page(user, csrf, install, {
                    "source": "Choose a logical or cold backup from the list."}))
            return self.send(200, backups_page.restore_page(user, csrf, install, source, ("source", source.name)))
        if action == "upload" and self.upload_dir is not None:
            try:
                upload_id = backups_page.take_upload(install, form.get("kind"), (self.upload_files.get("archive")
                                                                                or [None])[0])
            except SynedaraError as e:
                field = "kind" if str(e).startswith("kind:") else "archive"
                return self.send(400, backups_page.page(user, csrf, install, {field: str(e)}))
            source = backups_page.uploaded_source(install, upload_id)
            return self.send(200, backups_page.restore_page(user, csrf, install, source, ("upload", upload_id)))
        if action == "restore/apply":
            if form.get("upload"):
                source = backups_page.claim_upload(install, form["upload"])  # one restore per upload
                cleanup = [source.parent] if source else []
            else:
                source, cleanup = backups_page.listed_source(install, form.get("source", "")), []
            if source is None:
                return self.send(400, pages.message_page("Not restored", "That backup is no longer there.",
                                                         user=user, csrf=csrf))
            job_id = backups_page.start_restore(install, user, source, cleanup)
            self.server.log.info("restore started by %s as job %s from %s", user, job_id, source.name)
            return self.redirect(f"/backups/restore/{job_id}")
        if action == "release":
            return self.redirect(f"/jobs/{backups_page.release(install, user)}")
        if action == "snapshot":
            return self.redirect(f"/jobs/{backups_page.take_snapshot(install, user)}")
        if action == "compare":
            job_id, errors = backups_page.compare(install, user, form)
            if errors:
                return self.send(400, backups_page.page(user, csrf, install, errors))
            return self.redirect(f"/jobs/{job_id}")
        if action == "upgrade":
            return self.send(200, backups_page.confirm_upgrade(user, csrf))
        if action == "upgrade-accept":
            return self.send(200, backups_page.confirm_upgrade_accepting(user, csrf,
                                                                         backups_page.ticked_shape(install, form)))
        if action == "upgrade-accept/apply":
            try:
                job_id = backups_page.upgrade_accepting(install, user, form)
            except SynedaraError as e:
                return self.send(400, pages.message_page("Not started", str(e), user=user, csrf=csrf))
            self.server.log.info("upgrade started by %s as job %s", user, job_id)
            return self.redirect(f"/jobs/{job_id}")
        return self.send(404, pages.message_page("Not found", "There is no such action.", user=user, csrf=csrf))

    def machines(self, parts, method, form, user, csrf):
        """The Machines page (guide 7.9): /machines, /machines/address, /machines/connect, /machines/enroll/<job>."""
        install = self.server.install
        if parts == [] and method == "GET":
            return self.send(200, machines_page.page(user, csrf, install))
        if parts == ["address"] and method == "POST":
            if install.settings().get("SYNEDARA_LAN_URL"):
                return self.redirect("/machines")  # set already; it is changed with the other settings
            job_id, errors = machines_page.save_address(install, user, form)
            if errors:
                return self.send(400, machines_page.page(user, csrf, install, form, errors))
            return self.redirect(f"/jobs/{job_id}")
        if parts == ["connect"] and method == "POST":
            if not install.settings().get("SYNEDARA_LAN_URL"):
                return self.redirect("/machines")
            options, routing, values, errors = machines_page.check_connect(form, install)
            with self.server.enrolling:  # one at a time, also between two requests at once
                if not errors and machines_page.open_enrollment(install):
                    errors = {"bank": "An enrollment is already open (its listener holds the enrollment port): use "
                                      "it or cancel it first."}
                if errors:
                    return self.send(400, machines_page.page(user, csrf, install, values, errors))
                try:
                    job_id = machines_page.start(install, user, options, routing, values["agents"])
                except SynedaraError as e:
                    self.server.log.error("enrollment not started for %s: %s", user, e)
                    return self.send(503, pages.message_page("Not started", str(e), user=user, csrf=csrf))
            self.server.log.info("enrollment started by %s as job %s (bank %s)", user, job_id, options["bank"])
            return self.redirect(f"/machines/enroll/{job_id}")
        if len(parts) in (2, 3) and parts[0] == "enroll" and jobs.JOB_ID.match(parts[1]) and (
                len(parts) == 2 or machines_page.is_enrollment(install, parts[1])):
            if len(parts) == 2 and method == "GET":
                status, html = machines_page.enrollment_page(user, csrf, install, parts[1])
                return self.send(status, html)
            if parts[2:] == ["cancel"] and method == "POST":
                try:
                    jobs.cancel(install, parts[1])
                except SynedaraError as e:
                    return self.send(400, pages.message_page("Not cancelled", str(e), user=user, csrf=csrf))
                self.server.log.info("enrollment %s cancelled by %s", parts[1], user)
                return self.redirect(f"/machines/enroll/{parts[1]}")
        return self.send(404, pages.message_page("Not found", "There is no such page.", user=user, csrf=csrf))

    def access(self, path, method, form, user, csrf):
        """The Access page (guide 7.8)."""
        install = self.server.install
        if method == "GET" and path == "/access":
            return self.send(200, access_page.page(user, csrf, install))
        if method != "POST":
            return self.send(404, pages.message_page("Not found", "There is no such page.", user=user, csrf=csrf))
        changes = {"/access/password": access_page.change_password, "/access/admin-key": access_page.change_admin_key,
                   "/access/client-keys": access_page.import_client_keys}
        if path in changes:
            try:
                job_id, errors = changes[path](install, user, form)
            except SynedaraError as e:
                return self.send(400, pages.message_page("Not changed", str(e), user=user, csrf=csrf))
            if errors:
                return self.send(400, access_page.page(user, csrf, install, password_errors=errors))
            return self.redirect(f"/jobs/{job_id}")
        assignments, lines, values, errors = access_page.check(form, install)
        if errors:
            return self.send(400, access_page.page(user, csrf, install, values, errors))
        return self.send(200, access_page.confirm(user, csrf, assignments, lines))

    def rules(self, method, form, user, csrf):
        """The Rules page (guide 7.7)."""
        install = self.server.install
        if method == "GET":
            return self.send(200, rules_page.page(user, csrf, install))
        text = form.get("rules", "")
        error = rules_page.check(text)
        if error:
            return self.send(400, rules_page.page(user, csrf, install, text, error))
        if form.get("action") == "save":
            return self.redirect(f"/jobs/{rules_page.save(install, user, text)}")
        return self.send(200, rules_page.page(user, csrf, install, text))

    def bank_data(self, bank_id, action, method, form, user, csrf):
        """The bank data and documents page (guide 7.6)."""
        install = self.server.install
        if action == "" and method == "GET":
            return self.send(200, bank_data_page.page(user, csrf, install, bank_id))
        if method != "POST":
            return self.send(404, pages.message_page("Not found", "There is no such page.", user=user, csrf=csrf))
        starts = {"export-data": bank_data_page.export_data, "export-config": bank_data_page.export_config,
                  "repair-check": bank_data_page.repair_check}
        if action in starts:
            return self.redirect(f"/jobs/{starts[action](install, user, bank_id)}")
        if action == "repair":
            return self.send(200, bank_data_page.repair_confirm(user, csrf, bank_id))
        if action == "import" and self.upload_dir is not None:
            archive, errors = bank_data_page.check_import(install, bank_id, form, self.upload_files)
            if errors:
                return self.send(400, bank_data_page.page(user, csrf, install, bank_id, errors))
            job_id = bank_data_page.start_import(install, user, bank_id, archive, self.upload_dir)
            self.upload_kept = True
            return self.redirect(f"/jobs/{job_id}")
        if action == "documents" and self.upload_dir is not None:
            entries, errors = bank_data_page.check_documents(form, self.upload_files)
            if errors:
                return self.send(400, bank_data_page.page(user, csrf, install, bank_id, errors, form))
            job_id = bank_data_page.start_documents(install, user, bank_id, entries, self.upload_dir,
                                                    form.get("verify") == "yes")
            self.upload_kept = True
            return self.redirect(f"/jobs/{job_id}")
        return self.send(404, pages.message_page("Not found", "There is no such action.", user=user, csrf=csrf))

    def start_job(self, user, csrf, form):
        """A page's form starts an operation as a job: `request` is the operations core's request (JSON). The
        page tickets build these forms; the confirmation step (pages.confirm_page) repeats them with `confirm`."""
        try:
            request = json.loads(form.get("request", ""))
            if not isinstance(request, dict) or not isinstance(request.get("command"), list):
                raise ValueError("the request needs a command")
        except ValueError as e:
            return self.send(400, pages.message_page("Refused", f"This request cannot be run: {e}.", user=user,
                                                     csrf=csrf))
        job_id = jobs.start(self.server.install, request, user=user)
        self.server.log.info("job %s started by %s: %s", job_id, user, " ".join(map(str, request["command"])))
        return self.redirect(f"/jobs/{job_id}")

    def setup_account(self, method, form):
        accounts = self.server.accounts
        reset = accounts.exists()
        if not accounts.setup_open():
            if reset and not accounts.reset_pending():
                return self.redirect("/login")
            return self.send(403, pages.message_page(
                "Setup code needed", "No setup code is open. On the server, run synedara console reset-password "
                                     "for a new one."))
        cookie, token, set_cookie = self.pre_token()
        headers = {"Set-Cookie": set_cookie} if set_cookie else {}
        if method == "GET":
            return self.send(200, pages.setup_page(token, reset=reset), headers=headers)
        if not self.pre_valid(form):
            return self.send(403, pages.message_page("Refused", "This form has expired. Open the page again."))
        values = {k: form.get(k, "") for k in ("code", "user", "password", "password2")}
        errors = auth.password_problems(values["user"], values["password"], values["password2"])
        if not values["code"].strip():
            errors = {"code": "Enter the setup code.", **errors}
        if errors:
            return self.send(400, pages.setup_page(token, reset=reset, values=values, errors=errors), headers=headers)
        address = self.client_address[0]
        if not self.server.setup_throttle.begin(address):
            return self.send(429, pages.setup_page(token, reset=reset, values=values, errors={
                "code": "Too many wrong codes from this address. Wait 15 minutes, then try again."}), headers=headers)
        if not accounts.use_setup_code(values["code"]):
            self.server.log.warning("wrong or expired setup code from %s", address)
            return self.send(400, pages.setup_page(token, reset=reset, values=values,
                                                   errors={"code": "This setup code is wrong or no longer valid."}),
                             headers=headers)
        self.server.setup_throttle.succeeded(address)
        accounts.set_password(values["user"], values["password"])
        accounts.end_sessions()
        action = "console password set" if reset else "console account created"
        self.server.log.info("%s for %s from %s", action, values["user"], address)
        record(self.server.install, values["user"], action, values["user"], address)
        session = self.server.sessions.new(values["user"])
        return self.redirect("/", {"Set-Cookie": self.cookie(COOKIE, session)})

    def login(self, method, form):
        cookie, token, set_cookie = self.pre_token()
        headers = {"Set-Cookie": set_cookie} if set_cookie else {}
        if method == "GET":
            if self.server.sessions.get(self.cookies().get(COOKIE)):
                return self.redirect("/")
            return self.send(200, pages.login_page(token), headers=headers)
        if not self.pre_valid(form):
            return self.send(403, pages.message_page("Refused", "This form has expired. Open the page again."))
        address = self.client_address[0]
        values = {"user": form.get("user", "")}
        if self.server.accounts.reset_pending():
            return self.send(403, pages.login_page(token, values=values, errors={
                "password": "A password reset is pending: set the new password at /setup with the code that "
                            "synedara console reset-password printed."}), headers=headers)
        if not self.server.throttle.begin(address):
            self.server.log.warning("sign-in refused: too many wrong passwords from %s", address)
            return self.send(429, pages.login_page(token, values=values, errors={
                "password": "Too many wrong passwords. Wait 15 minutes, then try again."}), headers=headers)
        if not self.server.checks.acquire(timeout=5):
            return self.send(503, pages.login_page(token, values=values, errors={
                "password": "The Console is busy checking other sign-ins. Try again in a moment."}), headers=headers)
        try:
            right = self.server.accounts.check(values["user"], form.get("password", ""))
        finally:
            self.server.checks.release()
        if not right:
            self.server.log.warning("wrong user name or password from %s", address)
            return self.send(400, pages.login_page(token, values=values, errors={
                "password": "The user name or the password is wrong."}), headers=headers)
        self.server.throttle.succeeded(address)
        self.server.log.info("signed in: %s from %s", values["user"], address)
        session = self.server.sessions.new(values["user"])
        return self.redirect("/", {"Set-Cookie": self.cookie(COOKIE, session)})

    def changes(self):
        path = self.server.install.runtime / "console" / "changes.jsonl"
        if not path.exists():
            return []
        entries = []
        for line in path.read_text().splitlines()[-CHANGES_SHOWN:]:
            try:
                entries.append(json.loads(line))
            except ValueError:
                entries.append({"action": "(an unreadable line)"})
        return list(reversed(entries))
