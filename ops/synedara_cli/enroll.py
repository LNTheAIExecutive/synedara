"""Server side of the client rollout (guide §3.5, owner decision Phase 2.11).

`synedara client enroll` hands this install's client credentials to exactly one client
machine: it creates a short-lived single-use code, prints the one command to run on the
client, and serves the credentials once, to the first request that presents the code,
on the enrollment port of the LAN. Then it exits. Nothing is served unauthenticated and
nothing keeps listening.
"""
import hmac
import json
import re
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import clients
from .operations import plugin_version
from .util import SynedaraError, info

MAX_BAD_ATTEMPTS = 5
REQUEST_TIMEOUT = 10  # seconds a connection may stay silent: an idle one never holds the listener
MAX_MINUTES = 1440
ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"
CODE = re.compile(rf"^[{ALPHABET}]{{5}}(-[{ALPHABET}]{{5}}){{3}}$")
ROUTING_KEYS = {"mapPathToBank": dict, "retainTags": list, "optInPaths": list, "optInOnly": bool}


def new_code():
    """About 100 bits, in groups a person can read out: XXXXX-XXXXX-XXXXX-XXXXX."""
    raw = "".join(secrets.choice(ALPHABET) for _ in range(20))
    return "-".join(raw[i:i + 5] for i in range(0, 20, 5))


class _Enrollment:
    def __init__(self, code, payload):
        self.code = code
        self.payload = payload
        self.bad = 0
        self.done = threading.Event()
        self.lock = threading.Lock()  # requests run in threads: the code is handed out once, attempts counted once
        self.result = None
        self.client = {}


def make_handler(enrollment):
    class Handler(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT  # read when the server is made (tests shorten it)

        def log_message(self, *args):
            pass

        def _send(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            with enrollment.lock:
                if self.path != "/enroll" or enrollment.done.is_set():
                    return self._send(404, {"error": "not found"})
                presented = self.headers.get("X-Synedara-Code", "")
                if hmac.compare_digest(presented.encode(), enrollment.code.encode()):
                    self._send(200, enrollment.payload)
                    # What the client says about itself, for the registry (sanitised there).
                    enrollment.client = {"host": self.headers.get("X-Synedara-Host", ""),
                                         "agents": self.headers.get("X-Synedara-Agents", "")}
                    enrollment.result = ("enrolled", self.client_address[0])
                    enrollment.done.set()
                    return
                enrollment.bad += 1
                self._send(403, {"error": "wrong code"})
                if enrollment.bad >= MAX_BAD_ATTEMPTS:
                    enrollment.result = ("too many wrong codes", self.client_address[0])
                    enrollment.done.set()

    return Handler


def serve(bind, port, code, payload, minutes, on_ready=None, client=None):
    """Serve the payload once. `client`, a dict, receives what the enrolled client sent about itself."""
    enrollment = _Enrollment(code, payload)
    family = socket.AF_INET6 if ":" in bind else socket.AF_INET

    class Server(ThreadingHTTPServer):
        address_family = family
        daemon_threads = True

    try:
        server = Server((bind, int(port)), make_handler(enrollment))
    except OSError as e:
        raise SynedaraError(f"cannot listen on {bind}:{port} for enrollment: {e}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        if on_ready:
            on_ready(server.server_address[1])
        if not enrollment.done.wait(minutes * 60):
            enrollment.result = ("expired", None)
    finally:
        server.shutdown()
        server.server_close()
    if client is not None:
        client.update(enrollment.client)
    return enrollment.result


def read_code(path):
    """A code from a file, for the Console, which makes it with new_code: the format is checked; its randomness
    is the Console's (a code typed by hand would be guessable, so this option is not for people)."""
    try:
        code = Path(path).read_text().strip()
    except OSError as e:
        raise SynedaraError(f"--code-file {path}: {e}")
    if not CODE.match(code):
        raise SynedaraError(f"--code-file {path}: not an enrollment code (XXXXX-XXXXX-XXXXX-XXXXX)")
    return code


def read_routing(path, banks):
    try:
        routing = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise SynedaraError(f"--routing-file {path}: {e}")
    return check_routing(routing, banks)


def check_routing(routing, banks):
    """The routing for a machine, checked: the keys the client takes, text entries, banks on the list."""
    if not isinstance(routing, dict):
        raise SynedaraError("--routing-file: expected a JSON object")
    for key, value in routing.items():
        if key not in ROUTING_KEYS:
            raise SynedaraError(f"--routing-file: unknown key {key!r} (allowed: {', '.join(ROUTING_KEYS)})")
        if not isinstance(value, ROUTING_KEYS[key]):
            raise SynedaraError(f"--routing-file: {key} must be a {ROUTING_KEYS[key].__name__}")
    entries = list((routing.get("mapPathToBank") or {}).items()) + [(t, t) for t in routing.get("retainTags", [])] \
        + [(p, p) for p in routing.get("optInPaths", [])]
    if not all(isinstance(v, str) and v.strip() for pair in entries for v in pair):
        raise SynedaraError("--routing-file: entries must be non-empty text")
    unknown = sorted(set((routing.get("mapPathToBank") or {}).values()) - {b["id"] for b in banks})
    if unknown:
        raise SynedaraError(f"--routing-file: {', '.join(unknown)} not one of the configured banks")
    return routing


def cmd_client(install, runner, args):
    settings = install.settings()
    if args.action == "version":
        print(plugin_version())
        return 0
    lan_url = settings.get("SYNEDARA_LAN_URL")
    if not lan_url:
        raise SynedaraError("SYNEDARA_LAN_URL is not set: the address client machines use for this server "
                            "(e.g. http://server.lan:8750); set it with `synedara configure --set`")
    bank = args.bank or settings.get("SYNEDARA_CLIENT_DEFAULT_BANK") or install.banks()[0]["id"]
    if bank not in {b["id"] for b in install.banks()}:
        raise SynedaraError(f"bank {bank!r} is not one of the configured banks")
    if not 1 <= args.minutes <= MAX_MINUTES:
        raise SynedaraError(f"--minutes must be from 1 to {MAX_MINUTES}, got {args.minutes}")
    code = read_code(args.code_file) if getattr(args, "code_file", None) else new_code()
    routing = read_routing(args.routing_file, install.banks()) if getattr(args, "routing_file", None) else None
    payload = {"api_url": lan_url.rstrip("/"), "token": install.secrets()["SYNEDARA_TENANT_API_KEY"],
               "plugin_version": plugin_version(), "bank": bank,
               "page_trigger_cron": settings["SYNEDARA_GUARD_NIGHTLY_CRON"],
               "survey_refresh_commits": int(settings["SYNEDARA_CLIENT_SURVEY_REFRESH_COMMITS"]),
               "auto_inject": settings["SYNEDARA_CLIENT_AUTO_INJECT"],
               "ai": settings["SYNEDARA_AI"]}
    if routing:
        payload["routing"] = routing
    clients.load(install)  # a registry that cannot be read is refused before credentials are handed over
    port = settings["SYNEDARA_ENROLL_PORT"]

    def ready(bound_port):
        info(f"Enrollment open for {args.minutes} minute(s), one client, bank {bank}.")
        if getattr(args, "code_file", None):  # the Console's: its page shows the command, the job output does not
            info("The command for the machine is on the Synedara Console's enrollment page.\nWaiting ...")
            return
        info("On the client machine run:\n")
        info(f"  curl -fsS {lan_url.rstrip('/')}/synedara/synedara-client -o synedara-client && \\\n"
             f"  python3 synedara-client connect --server {lan_url.rstrip('/')} --enroll-port {bound_port} \\\n"
             f"    --code {code} --agents <agent>[,<agent>...]\n")
        info("Waiting ...")

    sent = {}
    outcome, peer = serve(settings["SYNEDARA_ENROLL_BIND"], port, code, payload, args.minutes, ready, client=sent)
    if outcome == "enrolled":
        host = clients.clean_host(sent.get("host"))
        key = clients.record(install, host, clients.clean_agents(sent.get("agents")), payload["plugin_version"], peer)
        info(f"Credentials handed to {peer} ({key}). Enrollment closed; the machine is in the client registry.")
        return 0
    raise SynedaraError(f"enrollment closed: {outcome}" + (f" (last from {peer})" if peer else ""))
