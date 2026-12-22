"""Live test install on the build host (guide Phase 4): ai=off, access=local, test bank ids,
generated secrets, the ports of stack/defaults.env.

Runs only with SYNEDARA_TEST_LIVE=1 (it pulls images and starts containers):

  SYNEDARA_TEST_LIVE=1 python3 -m unittest ops.tests.test_live -v

The install is left running for inspection unless SYNEDARA_TEST_LIVE_TEARDOWN=1, which
purges it (containers, network, volumes, runtime directory) at the end; a class whose setup fails is torn
down the same way, and a failed teardown is reported. The client step runs the official installer (codex, or
SYNEDARA_TEST_LIVE_AGENT=<agent>) in a temporary HOME; SYNEDARA_TEST_LIVE_AGENT=fake uses a stand-in npx.
Ports come from each install's own settings. The pre-push hook never runs these cases.

The access=online cases (Keycloak) run on their own install too: SYNEDARA_TEST_LIVE_ONLINE=1 runs
LiveOnlineTest with test hostnames under .test, reached through Host headers only.

The ai=on cases need an LLM credential and run on their own, because both installs use the same
container names: SYNEDARA_TEST_LIVE_LLM_ENV=<file> (0600, HINDSIGHT_API_LLM_* settings and keys,
as for `install --llm-env`) with SYNEDARA_TEST_LIVE_LLM_PROVIDER=<provider> runs LiveAiOnTest and
skips LiveInstallTest. SYNEDARA_TEST_LIVE_CODEX_LOGIN=<dir> also imports that Codex login (provider
openai-codex):

  SYNEDARA_TEST_LIVE=1 SYNEDARA_TEST_LIVE_LLM_PROVIDER=<provider> SYNEDARA_TEST_LIVE_LLM_ENV=llm.env \
    python3 -m unittest ops.tests.test_live -v

SYNEDARA_TEST_LIVE_BARE=1 runs the bare install and setup wizard, SYNEDARA_TEST_LIVE_TERMINAL=1 the terminal setup
(`install --interactive` in a pseudo-terminal), each on its own install.

SYNEDARA_TEST_LIVE_UPGRADE=1 installs on the previous engine release (UPGRADE_FROM, a test-only pin never written
to images.env), stores a document, and upgrades to the pin with `synedara upgrade` (guide §10.2).
"""
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import select
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synedara_cli.settings import REPO
from synedara_cli.util import read_env

LIVE = os.environ.get("SYNEDARA_TEST_LIVE") == "1" and os.environ.get("SYNEDARA_PRE_PUSH") != "1"  # never in the gate
LLM_ENV = os.environ.get("SYNEDARA_TEST_LIVE_LLM_ENV")
ONLINE = os.environ.get("SYNEDARA_TEST_LIVE_ONLINE") == "1"
BARE = os.environ.get("SYNEDARA_TEST_LIVE_BARE") == "1"
TERMINAL = os.environ.get("SYNEDARA_TEST_LIVE_TERMINAL") == "1"
UPGRADE = os.environ.get("SYNEDARA_TEST_LIVE_UPGRADE") == "1"
# One live mode per run (SYN-46): every class installs on the same container names and ports. With BARE, the
# LLM file switches the wizard's AI step on instead of selecting LiveAiOnTest.
_SELECTED = [mode for mode, on in (("ai", bool(LLM_ENV) and not BARE), ("online", ONLINE), ("bare", BARE),
                                   ("terminal", TERMINAL), ("upgrade", UPGRADE)) if on]
MODE = None if not LIVE else ("install" if not _SELECTED else _SELECTED[0] if len(_SELECTED) == 1 else "conflict")
CHOSEN_ADMIN_KEY = "synedara-live-admin-key"
CHOSEN_OAUTH_PASSWORD = "synedara-live-sign-in"


def admin_ui_login(base, key):
    """The admin UI's own sign-in (hindsight-control-plane/src/app/api/auth/login/route.ts), through the LAN
    gateway: the HTTP status."""
    import urllib.error
    import urllib.request
    request = urllib.request.Request(f"{base}/api/auth/login", json.dumps({"key": key}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as e:
        with e:
            return e.code
# The release before the pin, for the upgrade case only (guide Phase 5): v1.1.0, what installs ran before v1.3.0.
UPGRADE_FROM = ("ghcr.io/vectorize-io/hindsight:1.1.0@sha256:"
                "50311d02b4d5d2b7c5242bd336edf8735df8374eaad496a92f49c83b37d2aa06")
CLI = [sys.executable, str(REPO / "ops" / "synedara")]
BANKS = [{"id": "synedara-test-a", "mission": "Test bank A"}, {"id": "synedara-test-b", "mission": ""}]


@unittest.skipUnless(MODE == "conflict", "one live mode is selected")
class LiveModeConflictTest(unittest.TestCase):
    def test_only_one_live_mode_per_run(self):
        self.fail(f"select one live mode per run, not {', '.join(_SELECTED)}: the classes share container names "
                  "and ports")


class _LiveInstall(unittest.TestCase):
    """One test install in a temporary runtime directory, driven through the CLI. A class setup that fails part way
    is torn down like a finished class (SYN-46): no install and no crontab line is left behind unseen."""
    runtime = None

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        own = cls.__dict__.get("setUpClass")
        if own is None:
            return

        def set_up(klass, own=own):
            try:
                own.__func__(klass)
            except BaseException:
                klass.tearDownClass()
                raise
        cls.setUpClass = classmethod(set_up)

    @classmethod
    def tearDownClass(cls):
        if cls.runtime and os.environ.get("SYNEDARA_TEST_LIVE_TEARDOWN") == "1":
            from synedara_cli.settings import Install
            if not Install(cls.runtime).exists():  # stopped before its install saved settings: nothing was started
                shutil.rmtree(cls.workdir, ignore_errors=True)
                return
            result = cls.run_cli("uninstall", "--yes", "--purge", "--i-know", check=False, timeout=1800)
            if result.returncode != 0:  # reported, and the workdir kept for a look
                raise AssertionError(f"teardown of {cls.runtime} failed (exit {result.returncode}):\n"
                                     f"{result.stdout}\n{result.stderr}")
            shutil.rmtree(cls.workdir, ignore_errors=True)
        elif cls.runtime:
            print(f"\nlive install left running: runtime {cls.runtime}\n  remove with: "
                  f"{' '.join(CLI)} --runtime-dir {cls.runtime} uninstall --yes --purge --i-know")

    @classmethod
    def port(cls, key):
        """A port of this install, from its own settings (SYN-46)."""
        from synedara_cli.settings import Install
        return Install(cls.runtime).settings()[key]

    @classmethod
    def lan(cls):
        return f"http://127.0.0.1:{cls.port('SYNEDARA_LAN_PORT')}"

    @classmethod
    def console(cls):
        return f"http://127.0.0.1:{cls.port('SYNEDARA_CONSOLE_PORT')}"

    @classmethod
    def run_cli(cls, *args, check=True, timeout=1800):
        result = subprocess.run([*CLI, "--runtime-dir", str(cls.runtime), *args], text=True, capture_output=True,
                                timeout=timeout)
        if check and result.returncode != 0:
            raise AssertionError(f"synedara {' '.join(args)} exited {result.returncode}:\n{result.stdout}\n{result.stderr}")
        return result

    def api(self):
        from synedara_cli.api import Api
        return Api(self.lan(), read_env(self.runtime / "secrets.env")["SYNEDARA_TENANT_API_KEY"])


@unittest.skipUnless(MODE == "install",
                     "live install test: set SYNEDARA_TEST_LIVE=1 on the build host (without "
                     "SYNEDARA_TEST_LIVE_LLM_ENV, _ONLINE, _BARE, _TERMINAL or _UPGRADE, which select their own cases)")
class LiveInstallTest(_LiveInstall):
    @classmethod
    def setUpClass(cls):
        pins = read_env(REPO / "stack" / "images.env")
        if pins["SYNEDARA_EMBEDDINGS_MODEL_DIGEST"] == "UNRESOLVED":
            raise AssertionError("stack/images.env: SYNEDARA_EMBEDDINGS_MODEL_DIGEST is UNRESOLVED; the first "
                                 "install attempt prints the digest to record")
        cls.workdir = Path(tempfile.mkdtemp(prefix="synedara-live-"))
        cls.runtime = cls.workdir / "runtime"
        banks = cls.workdir / "banks.json"
        banks.write_text(json.dumps(BANKS))
        cls.run_cli("install", "--no-schedule", "--banks-file", str(banks),
                    "--set", "SYNEDARA_LAN_URL=http://127.0.0.1:8750", timeout=3600)


    def test_01_status(self):
        out = self.run_cli("status").stdout
        self.assertIn("synedara-engine", out)
        self.assertIn("synedara-test-a, synedara-test-b", out)

    def test_02_check(self):
        result = self.run_cli("check", check=False)
        # A test checkout may carry local edits; everything else must pass.
        fails = [line for line in result.stdout.splitlines() if line.startswith("FAIL") and "local edits" not in line]
        self.assertEqual(fails, [], result.stdout)

    def test_03_guard(self):
        self.assertIn("OK no findings", self.run_cli("guard").stdout)

    def test_04_backup_restore_snapshot(self):
        before = self.workdir / "before.json"
        self.run_cli("snapshot", "take", str(before))
        backup = self.run_cli("backup").stdout.split("Backup written: ")[1].strip()
        self.assertEqual(stat.S_IMODE(os.stat(Path(backup) / "manifest.json").st_mode), 0o600)  # Phase 7.11
        self.assertEqual(stat.S_IMODE(os.stat(before).st_mode), 0o600)
        restored = self.run_cli("restore", backup, "--yes", timeout=3600)
        self.assertIn("no tasks held by other worker ids", restored.stdout)  # restore's release step (SYN-16)
        after = self.workdir / "after.json"
        self.run_cli("snapshot", "take", str(after))
        compared = self.run_cli("snapshot", "compare", str(before), str(after), check=False)
        self.assertEqual(compared.returncode, 0, compared.stdout)

    def test_05_cold_backup(self):
        out = self.run_cli("backup", "--cold", timeout=3600).stdout
        path = Path(out.split("Backup written: ")[1].strip())
        self.assertTrue((path / "engine-pg0").is_dir())
        self.assertIn("synedara-engine", self.run_cli("status").stdout)

    def installer(self):
        """(agent, npx): the official installer (SYN-46: by default, for codex, in the temporary HOME), or a stand-in
        only when SYNEDARA_TEST_LIVE_AGENT=fake."""
        agent = os.environ.get("SYNEDARA_TEST_LIVE_AGENT") or "codex"
        npx = shutil.which("npx")
        if agent != "fake" and not npx:
            raise AssertionError("the official installer needs npx on PATH; or set SYNEDARA_TEST_LIVE_AGENT=fake")
        if agent == "fake":
            agent = "codex"
            npx = str(self.workdir / "fake-npx")
            # Stands in for the official installer: registers codex's hooks and MCP table where 0.8.8 does.
            Path(npx).write_text(
                "#!/usr/bin/env python3\nimport json, os\nfrom pathlib import Path\n"
                "home = Path(os.environ['HOME']) / '.codex'\nhome.mkdir(parents=True, exist_ok=True)\n"
                "hooks = {e: [{'hooks': [{'type': 'command', 'command': f'node {s}'}]}] for e, s in ("
                "('SessionStart', 'codex-sessionstart-hook.js'), ('UserPromptSubmit', 'codex-hook.js'), "
                "('Stop', 'codex-stop-hook.js'))}\n"
                "(home / 'hooks.json').write_text(json.dumps({'hooks': hooks}))\n"
                "(home / 'config.toml').write_text('[mcp_servers.hindsight]\\ncommand = \"node\"\\n')\n")
            os.chmod(npx, 0o755)
        return agent, npx

    def enrollment(self, *extra):
        """A running `client enroll` and its (code, port)."""
        enroll = subprocess.Popen([*CLI, "--runtime-dir", str(self.runtime), "client", "enroll", "--minutes", "2",
                                   *extra], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        code, port = None, None
        deadline = time.monotonic() + 30
        lines = []
        while time.monotonic() < deadline and code is None:
            line = enroll.stdout.readline()
            lines.append(line)
            if "--code" in line:
                code = line.split("--code")[1].split()[0]
            if "--enroll-port" in line:
                port = line.split("--enroll-port")[1].split()[0]
        self.assertIsNotNone(code, "".join(lines))
        threading.Thread(target=enroll.stdout.read, daemon=True).start()
        return enroll, code, port

    def test_06_client_connect(self):
        home = self.workdir / "client-home"
        home.mkdir()
        agent, npx = self.installer()
        enroll, code, port = self.enrollment()
        client = subprocess.run([sys.executable, str(REPO / "plugin" / "public" / "synedara-client"), "--home",
                                 str(home), "--npx", npx, "connect", "--server", self.lan(),
                                 "--code", code, "--enroll-port", port, "--agents", agent],
                                text=True, capture_output=True, timeout=600)
        enroll.wait(30)
        self.assertEqual(client.returncode, 0, client.stdout + client.stderr)
        self.assertEqual(enroll.returncode, 0)
        config = json.loads((home / ".hindsight" / "coding-agent.json").read_text())
        self.assertEqual(config["apiUrl"], self.lan())
        self.assertIs(config["autoUpdate"], False)
        # Phase 6.5: server defaults at enrollment, and `set` against the real bank list
        self.assertEqual(config["surveyRefreshCommits"], 0)
        self.assertEqual(config["autoInject"], "none")  # the live install runs ai=off
        client_cli = [sys.executable, str(REPO / "plugin" / "public" / "synedara-client"), "--home", str(home)]
        changed = subprocess.run([*client_cli, "set", "--map-path", "~/synedara-test=synedara-test-b",
                                  "--tag", "host:{hostname}"], text=True, capture_output=True, timeout=120)
        self.assertEqual(changed.returncode, 0, changed.stderr)
        config = json.loads((home / ".hindsight" / "coding-agent.json").read_text())
        self.assertEqual(config["mapPathToBank"], {"~/synedara-test": "synedara-test-b"})
        refused = subprocess.run([*client_cli, "set", "--bank", "synedara-test-unlisted"], text=True,
                                 capture_output=True, timeout=120)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("synedara-test-unlisted", refused.stderr)
        # Phase 6.7: the bank table reached the plugin's toolGuideExtra
        self.assertIn("<!-- synedara:instructions:begin -->", config.get("toolGuideExtra", ""))
        self.assertIn("`synedara-test-a`", config["toolGuideExtra"])
        # Phase 6.6: verified after install, recorded in the server's registry, seen in the access log
        self.assertIn("verified", client.stdout)
        registry = json.loads((self.runtime / "clients.json").read_text())
        self.assertEqual(len(registry), 1)
        entry = next(iter(registry.values()))
        self.assertEqual(entry["agents"], [agent])
        status = self.run_cli("status").stdout
        self.assertIn("Client machines (1):", status)
        # a plugin request (the fake npx makes none): the access log gives its version, never the credential
        import urllib.request
        from synedara_cli import clients
        from synedara_cli.instructions import path_key
        token = read_env(self.runtime / "secrets.env")["SYNEDARA_TENANT_API_KEY"]
        plugin = (REPO / "plugin" / "public" / "plugin-version").read_text().strip()
        request = urllib.request.Request(f"{self.lan()}/v1/default/banks", headers={
            "Authorization": f"Bearer {token}", "User-Agent": f"hindsight-coding-agents/{plugin}"})
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=10).read()
        logs = subprocess.run(["docker", "logs", "synedara-gateway"], text=True, capture_output=True, timeout=120)
        text = logs.stdout + logs.stderr
        self.assertNotIn(token, text)
        self.assertIn('"Authorization":["REDACTED"]', text)
        self.assertIn(plugin, [version for _, version in clients.sightings(text).values()])
        self.assertNotIn(path_key(token), text)  # the instructions fetch is not logged

    def test_07_gateway_serves_client_files(self):
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{self.lan()}/synedara/plugin-version", timeout=10) as resp:
            self.assertEqual(resp.read().decode().strip(),
                             (REPO / "plugin" / "public" / "plugin-version").read_text().strip())
        with opener.open(f"{self.lan()}/synedara/synedara-client", timeout=10) as resp:
            self.assertIn(b"Synedara client", resp.read())
        # Phase 6.7: instructions at the key-derived path only, never listed
        from synedara_cli.instructions import path_key
        key = path_key(read_env(self.runtime / "secrets.env")["SYNEDARA_TENANT_API_KEY"])
        with opener.open(f"{self.lan()}/synedara/i/{key}.md", timeout=10) as resp:
            self.assertIn(b"## Memory banks", resp.read())
        import urllib.error
        for path in ("/synedara/i/", "/synedara/i/nope.md"):
            with self.assertRaises(urllib.error.HTTPError) as e:
                opener.open(f"{self.lan()}{path}", timeout=10)
            self.assertEqual(e.exception.code, 404)

    def test_08_bank_configuration(self):
        """Phase 6.1 on the real engine: full configuration through the template import, idempotence,
        nothing omitted changed or deleted, export round trip, drift, and the allowlist on imports."""
        from synedara_cli.util import SynedaraError
        template = {"version": "1",
                    "bank": {"retain_mission": "Extract decisions.", "disposition_skepticism": 4,
                             "enable_auto_consolidation": False},
                    "directives": [{"name": "synedara-test-directive", "content": "Name the source.", "priority": 3}]}
        banks = [{"id": "synedara-test-a", "mission": "Test bank A", "template": template,
                  "webhooks": [{"url": "https://hooks.synedara.test/a", "event_types": ["retain.completed"]}]},
                 {"id": "synedara-test-b", "mission": ""}]
        path = self.workdir / "banks-full.json"
        path.write_text(json.dumps(banks))
        self.run_cli("configure", "--banks-file", str(path), "--accept-bank-diff")
        api = self.api()
        live = api.export_bank("synedara-test-a")
        self.assertEqual(live["bank"]["retain_mission"], "Extract decisions.")
        self.assertEqual(live["bank"]["reflect_mission"], "Test bank A")
        self.assertEqual([d["name"] for d in live["directives"]], ["synedara-test-directive"])
        self.assertEqual([h["url"] for h in api.list_webhooks("synedara-test-a")], ["https://hooks.synedara.test/a"])
        # a directive and a config value the file does not mention survive a re-apply
        api.import_bank("synedara-test-a", {"version": "1", "bank": {"disposition_empathy": 2},
                                            "directives": [{"name": "synedara-test-live-only", "content": "x"}]})
        again = self.run_cli("configure")
        self.assertIn("bank synedara-test-a: unchanged", again.stdout)
        live = api.export_bank("synedara-test-a")
        self.assertEqual(live["bank"]["disposition_empathy"], 2)
        self.assertEqual(sorted(d["name"] for d in live["directives"]),
                         ["synedara-test-directive", "synedara-test-live-only"])
        # export round trip: the captured file applied again changes nothing
        captured = self.workdir / "captured.json"
        self.run_cli("bank", "export", "synedara-test-a", "synedara-test-b", "--out", str(captured))
        self.assertIn("bank synedara-test-a: unchanged",
                      self.run_cli("configure", "--banks-file", str(captured)).stdout)
        # drift: an edit outside the file fails check, until applied again
        api.import_bank("synedara-test-a", {"version": "1", "bank": {"retain_mission": "changed live"}})
        result = self.run_cli("check", check=False)
        self.assertIn("bank synedara-test-a: bank.retain_mission", result.stdout)
        self.run_cli("configure", "--banks-file", str(path), "--accept-bank-diff")
        self.assertNotIn("bank synedara-test-a: bank.", self.run_cli("check", check=False).stdout)
        # dry run validates; the allowlist refuses an import into an unlisted bank
        with self.assertRaisesRegex(SynedaraError, "retain_extraction_mode"):
            api.import_bank("synedara-test-a", {"version": "1", "bank": {"retain_extraction_mode": "loose"}},
                            dry_run=True)
        api.import_bank("synedara-test-a", {"version": "1", "bank": {"retain_mission": "Extract decisions."}})
        with self.assertRaisesRegex(SynedaraError, "HTTP 403"):
            api.import_bank("synedara-test-unlisted", {"version": "1", "bank": {"retain_mission": "x"}})
        self.assertIsNone(api.export_bank("synedara-test-unlisted"))

    def test_09_codex_login_placement(self):
        """Phase 6.2 with the real engine image: the image's user is uid 1000, an imported Codex login ends up
        owned by it at 0600, and that user can rotate the token in place (temp file + rename), as upstream does.
        The ai=on run with a real login belongs to the Phase 5 ai=on step (owner's credential)."""
        from synedara_cli import llm
        from synedara_cli.settings import Install
        from synedara_cli.util import Runner
        install = Install(self.runtime)
        settings = install.settings()
        image = settings.get("SYNEDARA_ENGINE_IMAGE_OVERRIDE") or settings["SYNEDARA_ENGINE_IMAGE_PIN"]
        uid = subprocess.run(["docker", "run", "--rm", "--entrypoint", "id", image, "-u"], text=True,
                             capture_output=True, check=True, timeout=120).stdout.strip()
        self.assertEqual(uid, str(llm.ENGINE_UID))
        source = self.workdir / "codex-src"
        source.mkdir()
        (source / "auth.json").write_text(json.dumps({"tokens": {"refresh_token": "synedara-test-only"}}))
        scratch = Install(self.workdir / "codex-rt")
        calls = []

        class Recording(Runner):
            def run(self, args, **kwargs):
                calls.append(list(args))
                return super().run(args, **kwargs)
        # as another uid than the engine's: ownership goes through the short root container
        with mock.patch.object(llm.os, "geteuid", return_value=llm.ENGINE_UID + 1):
            llm.place_logins(scratch, Recording(), image, llm.read_logins([str(source)]))
        self.assertTrue(any(c[:2] == ["docker", "run"] and "chown" in c for c in calls), calls)
        dest = scratch.runtime / "llm" / "codex"
        probe = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", "1000:1000", "--entrypoint", "sh",
                                "-v", f"{dest}:/t", image, "-c",
                                "stat -c '%u %a' /t/auth.json && echo '{}' > /t/.auth.tmp && mv /t/.auth.tmp /t/auth.json"],
                               text=True, capture_output=True, timeout=120)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout.split("\n")[0], "1000 600")
        llm.Placer(Runner(), image).remove(scratch.runtime / "llm")

    def test_10_operations_hardening(self):
        """Phase 6.3 on the real stack: opt-out label, allowlist refusal logged with the remedy, per-bank
        export, import and repair, worker-status read by restore's release step, and the release command."""
        from synedara_cli.util import SynedaraError
        for name in ("synedara-gateway", "synedara-engine", "synedara-embeddings"):
            label = subprocess.run(["docker", "inspect", "--format",
                                    '{{index .Config.Labels "com.centurylinklabs.watchtower.enable"}}', name],
                                   text=True, capture_output=True, check=True, timeout=120).stdout.strip()
            self.assertEqual(label, "false", name)
        api = self.api()
        with self.assertRaises(SynedaraError) as refused:
            api.retain("synedara-test-unlisted", "x", "synedara-test-doc")
        self.assertIn("HTTP 403", str(refused.exception))
        self.assertIn("synedara configure --bank synedara-test-unlisted", str(refused.exception))
        logs = subprocess.run(["docker", "logs", "--since", "2m", "synedara-engine"], text=True, capture_output=True,
                              timeout=120)
        self.assertIn("bank allowlist: refused retain on bank 'synedara-test-unlisted'", logs.stdout + logs.stderr)
        # export-data -> import-data into a new, empty listed bank; the stored memory comes back
        marker = f"synedara live export marker {time.time_ns()}"
        api.retain("synedara-test-a", marker, "synedara-test-export-doc")
        archive = self.workdir / "bank-a.zip"
        self.run_cli("bank", "export-data", "synedara-test-a", "--out", str(archive))
        self.assertGreater(archive.stat().st_size, 0)
        self.run_cli("configure", "--bank", "synedara-test-c=")
        self.run_cli("bank", "import-data", "synedara-test-c", str(archive), "--yes", timeout=3600)
        hits = api.recall("synedara-test-c", marker).get("results", [])
        self.assertTrue(any(marker in h.get("text", "") for h in hits), hits)
        api.delete_document("synedara-test-a", "synedara-test-export-doc")
        self.assertRegex(self.run_cli("bank", "repair", "synedara-test-a", "--dry-run").stdout,
                         "already present|nothing to repair")
        # the release step parses the real worker-status output
        from synedara_cli.operations import release_other_workers
        from synedara_cli.settings import Install
        from synedara_cli.stack import Stack
        from synedara_cli.util import Runner
        install = Install(self.runtime)
        self.assertEqual(release_other_workers(Stack(install, Runner()), install.settings(), False), [])
        # the release command itself, on an id that holds no task (a foreign task cannot be made here)
        released = subprocess.run(["docker", "exec", "synedara-engine", "hindsight-admin", "decommission-worker",
                                   "synedara-test-other-worker", "--yes"], text=True, capture_output=True, timeout=600)
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertIn("No tasks found for worker 'synedara-test-other-worker'", released.stdout)

    def test_11_llm_probe_in_the_engine(self):
        """Phase 6.4: the per-member verification runs in the real engine image through upstream's own
        construction path, with no credential: a mock primary passes, an unreachable member fails on its own.
        The ai=on run with real providers, and the guard's page reset on real pages, belong to the Phase 5
        ai=on step (owner's credential)."""
        from synedara_cli import llm_probe
        env = {"HINDSIGHT_API_LLM_PROVIDER": "mock", "HINDSIGHT_API_LLM_MODEL": "mock-model",
               "HINDSIGHT_API_LLM_STRATEGY": '{"mode":"failover"}', "HINDSIGHT_API_LLM_1_PROVIDER": "openai",
               "HINDSIGHT_API_LLM_1_MODEL": "synedara-test-model", "HINDSIGHT_API_LLM_1_API_KEY": "synedara-test-key",
               "HINDSIGHT_API_LLM_1_BASE_URL": "http://127.0.0.1:9/v1", "HINDSIGHT_API_LLM_1_MAX_RETRIES": "0"}
        cmd = ["docker", "exec", "-i"] + [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        out = subprocess.run([*cmd, "synedara-engine", "python3", "-I", "-"], input=Path(llm_probe.__file__).read_text(),
                             text=True, capture_output=True, timeout=900)
        rows = [json.loads(line[len(llm_probe.PREFIX):]) for line in out.stdout.splitlines()
                if line.startswith(llm_probe.PREFIX)]
        self.assertEqual([(r["role"], r["provider"], r["status"]) for r in rows],
                         [("primary", "mock", "ok"), ("member 1", "openai", "failed")], out.stderr[-2000:])

    def test_12_document_ingest(self):
        """Phase 6.8 on the real engine: ingest replaces by document id, never duplicates, and --verify reads the
        stored text back."""
        docs = self.workdir / "ingest"
        docs.mkdir(exist_ok=True)
        (docs / "a.md").write_text("Synedara live ingest document, version one.\n")
        manifest = docs / "manifest.json"
        manifest.write_text(json.dumps([{"file": "a.md", "document_id": "synedara-test-ingest-doc",
                                         "tags": ["synedara-test"], "context": "live test"}]))
        out = self.run_cli("ingest", "synedara-test-a", str(manifest), "--verify").stdout
        self.assertIn("verified", out)
        (docs / "a.md").write_text("Synedara live ingest document, version two.\n")
        self.assertIn("verified", self.run_cli("ingest", "synedara-test-a", str(manifest), "--verify").stdout)
        api = self.api()
        stored = api.get_document("synedara-test-a", "synedara-test-ingest-doc")
        self.assertEqual(stored["original_text"], "Synedara live ingest document, version two.\n")
        listing = api.get("/v1/default/banks/synedara-test-a/documents?limit=1000")
        ids = [d.get("id") for d in listing.get("items", [])]
        self.assertEqual(ids.count("synedara-test-ingest-doc"), 1)
        refused = self.run_cli("ingest", "synedara-test-unlisted", str(manifest), check=False)
        self.assertEqual(refused.returncode, 1)
        api.delete_document("synedara-test-a", "synedara-test-ingest-doc")

    def test_13_operations_core_and_removals(self):
        """Phase 7.1 on the real engine: preview with the engine dry-run writes nothing; an unset setting leaves
        the engine container; a webhook secret is rotated in place; a directive and a webhook are removed from the
        banks file and live with no drift left; a bank is deleted after its data export; run-json from code.
        Realm password and trusted-hosts clearing need access=online: SYN-34's online step."""
        api = self.api()
        before = (self.runtime / "banks.json").read_text()
        out = self.run_cli("configure", "--preview", "--bank", "synedara-test-p=preview").stdout
        self.assertIn("bank synedara-test-p: added to the list", out)
        self.assertEqual((self.runtime / "banks.json").read_text(), before)
        self.assertIsNone(api.export_bank("synedara-test-p"))

        def engine_env():
            return subprocess.run(["docker", "inspect", "--format", "{{json .Config.Env}}", "synedara-engine"],
                                  text=True, capture_output=True, check=True, timeout=120).stdout
        self.run_cli("configure", "--engine-setting", "HINDSIGHT_API_LLM_OUTPUT_LANGUAGE=English")
        self.assertIn("HINDSIGHT_API_LLM_OUTPUT_LANGUAGE=English", engine_env())
        self.run_cli("configure", "--unset-engine-setting", "HINDSIGHT_API_LLM_OUTPUT_LANGUAGE")
        self.assertNotIn("HINDSIGHT_API_LLM_OUTPUT_LANGUAGE", engine_env())

        hook = "https://hooks.synedara.test/rotated"
        banks = json.loads(before)
        entry = next(b for b in banks if b["id"] == "synedara-test-a")
        entry.setdefault("webhooks", []).append({"url": hook, "secret_key": "SYNEDARA_WEBHOOK_SECRET_LIVE"})
        path = self.workdir / "banks-rotate.json"
        path.write_text(json.dumps(banks))
        secrets = self.workdir / "webhook-secret.env"
        secrets.write_text("SYNEDARA_WEBHOOK_SECRET_LIVE=synedara-test-first\n")
        secrets.chmod(0o600)
        self.run_cli("configure", "--banks-file", str(path), "--secrets-file", str(secrets), "--accept-bank-diff")
        secrets.write_text("SYNEDARA_WEBHOOK_SECRET_LIVE=synedara-test-second\n")
        self.assertIn("SYNEDARA_WEBHOOK_SECRET_LIVE rotated on 1 webhook(s)",
                      self.run_cli("configure", "--secrets-file", str(secrets)).stdout)

        self.run_cli("bank", "remove", "synedara-test-a", "--directive", "synedara-test-directive", "--webhook", hook,
                     "--yes")
        self.assertNotIn(hook, [h["url"] for h in api.list_webhooks("synedara-test-a")])
        self.assertNotIn("synedara-test-directive", [d["name"] for d in api.list_directives("synedara-test-a")])
        fails = [line for line in self.run_cli("check", check=False).stdout.splitlines()
                 if line.startswith("FAIL") and "bank synedara-test-a:" in line]
        self.assertEqual(fails, [])

        self.run_cli("configure", "--bank", "synedara-test-d=")
        api.retain("synedara-test-d", "synedara live delete marker", "synedara-test-delete-doc")
        out = self.run_cli("bank", "delete", "synedara-test-d", "--yes", "--confirm-id", "synedara-test-d").stdout
        archive = Path(next(line.split("data export: ", 1)[1] for line in out.splitlines() if "data export: " in line))
        self.assertGreater(archive.stat().st_size, 0)
        self.assertIsNone(api.export_bank("synedara-test-d"))
        self.assertNotIn("synedara-test-d", read_env(self.runtime / "settings.env")["SYNEDARA_BANKS"].split(","))

        done = subprocess.run([*CLI, "run-json"], input=json.dumps({"command": ["status"],
                                                                    "runtime_dir": str(self.runtime)}),
                              text=True, capture_output=True, timeout=600)
        rows = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual(rows[-1]["outcome"], "ok", rows[-1])
        self.assertTrue(any("synedara-engine" in r.get("text", "") for r in rows[:-1]))

    def test_14_console(self):
        """Phase 7.2 on the build host: install started the Console and set its start at boot (crontab, asked
        for in the SYN-34 run, rule 5); the admin account is created with a setup code, a sign-in works, and a
        job runs to its result through the Console's own process."""
        import http.cookiejar
        import re
        import urllib.parse
        import urllib.request
        self.assertIn("running", self.run_cli("console", "status").stdout)
        crontab = subprocess.run(["crontab", "-l"], text=True, capture_output=True, timeout=120).stdout
        self.assertEqual(crontab.count(f"# synedara-console {self.runtime}"), 2)
        code = re.search(r"[A-Z0-9]{5}(-[A-Z0-9]{5}){3}", self.run_cli("console", "reset-password").stdout).group(0)
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        base = self.console()

        def post(path, fields):
            page = opener.open(base + path, timeout=30).read().decode()
            csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
            return opener.open(urllib.request.Request(base + path, urllib.parse.urlencode(
                {"csrf": csrf, **fields}).encode()), timeout=30)
        post("/setup", {"code": code, "user": "admin", "password": "synedara-live-console",
                        "password2": "synedara-live-console"})
        self.assertIn("Overview", opener.open(base + "/", timeout=30).read().decode())
        from synedara_cli.settings import Install
        from synedara_console import jobs
        job = jobs.start(Install(self.runtime), {"command": ["status"]}, user="admin")
        for _ in range(300):
            state = json.loads(opener.open(f"{base}/jobs/{job}/events", timeout=30).read().decode())
            if state["status"] != "running":
                break
            time.sleep(1)
        self.assertEqual(state["status"], "ok", state)
        self.assertIn("Change log", opener.open(base + "/changes", timeout=30).read().decode())

    def test_16_banks_page_paths(self):
        """Phase 7.5 on the real engine: --remove-unlisted-items removes an unlisted item and resets an unlisted
        setting (DELETE .../config, then the file's settings again), and adopting a change made outside the banks
        file leaves no difference for `check`."""
        api = self.api()
        outside = {"version": "1", "bank": {"retain_mission": "set outside the file"},
                   "directives": [{"name": "synedara-test-outside", "content": "x"}]}
        api.import_bank("synedara-test-b", outside)
        out = self.run_cli("configure", "--preview", "--remove-unlisted-items", "synedara-test-b").stdout
        self.assertIn("directive 'synedara-test-outside': removed (not in the banks file)", out)
        self.assertIn("bank.retain_mission: removed (not in the banks file; the engine's default applies)", out)
        self.run_cli("configure", "--remove-unlisted-items", "synedara-test-b", "--accept-bank-diff")
        self.assertNotIn("synedara-test-outside", [d["name"] for d in api.list_directives("synedara-test-b")])
        self.assertNotIn("retain_mission", api.export_bank("synedara-test-b").get("bank") or {})
        api.import_bank("synedara-test-b", outside)
        self.run_cli("bank", "adopt", "synedara-test-b")
        lines = [line for line in self.run_cli("check", check=False).stdout.splitlines()
                 if "bank synedara-test-b:" in line]
        self.assertEqual([line for line in lines if line.startswith("FAIL") or "not in the banks file" in line], [])
        self.assertTrue((self.runtime / "last-check.json").exists())

    def test_17_masked_configuration_export(self):
        """Phase 7.6: the Console's configuration download (`bank export --out --masked`) holds no webhook URL path,
        header or parameter value from the real engine, and is written 0600."""
        target = self.runtime / "masked-entry.json"
        self.run_cli("bank", "export", "synedara-test-a", "--out", str(target), "--masked")
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        for hook in json.loads(target.read_text())[0].get("webhooks") or []:
            self.assertIn("<redacted", hook["url"])
            config = hook.get("http_config") or {}
            for part in ("headers", "params"):
                self.assertTrue(all(v == "<redacted>" for v in (config.get(part) or {}).values()))
        target.unlink()

    def test_18_client_connect_with_routing_from_the_server(self):
        """Phase 7.9: routing chosen on the server travels with the credentials; the machine types none."""
        home = self.workdir / "client-home-routed"
        home.mkdir()
        agent, npx = self.installer()
        routing = self.workdir / "routing.json"
        routing.write_text(json.dumps({"mapPathToBank": {"~/synedara-routed": "synedara-test-b"},
                                       "retainTags": ["routed:{hostname}"]}))
        enroll, code, port = self.enrollment("--routing-file", str(routing))
        client = subprocess.run([sys.executable, str(REPO / "plugin" / "public" / "synedara-client"), "--home",
                                 str(home), "--npx", npx, "connect", "--server", self.lan(),
                                 "--code", code, "--enroll-port", port, "--agents", agent],
                                text=True, capture_output=True, timeout=600)
        enroll.wait(30)
        self.assertEqual(client.returncode, 0, client.stdout + client.stderr)
        config = json.loads((home / ".hindsight" / "coding-agent.json").read_text())
        self.assertEqual(config["mapPathToBank"], {"~/synedara-routed": "synedara-test-b"})
        self.assertEqual(config["retainTags"], [f"routed:{socket.gethostname().split('.')[0]}"])

    def test_19_instructions_reach_clients_without_a_restart(self):
        """SYN-25: new operator rules are served at the key path at once; the gateway is not restarted."""
        import urllib.request
        from synedara_cli.instructions import path_key
        started = self.started_at("synedara-gateway")
        rules = self.workdir / "rules.md"
        rules.write_text("Synedara live rule: store decisions with their reason.")
        self.run_cli("instructions", "--set", str(rules))
        key = path_key(read_env(self.runtime / "secrets.env")["SYNEDARA_TENANT_API_KEY"])
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{self.lan()}/synedara/i/{key}.md", timeout=10) as resp:
            self.assertIn(b"Synedara live rule: store decisions with their reason.", resp.read())
        self.assertEqual(self.started_at("synedara-gateway"), started)

    def started_at(self, name):
        return subprocess.run(["docker", "inspect", "--format", "{{.State.StartedAt}}", name], text=True,
                              capture_output=True, check=True, timeout=120).stdout.strip()

    def test_20_stop_and_start_the_stack(self):
        """SYN-28: `down` stops the stack, `up` brings it back healthy; the Console keeps running throughout."""
        self.run_cli("down", timeout=1800)
        self.assertEqual(subprocess.run(["docker", "ps", "-q", "--filter", "name=synedara-engine"], text=True,
                                        capture_output=True, timeout=120).stdout.strip(), "")
        self.assertIn("running", self.run_cli("console", "status").stdout)
        self.run_cli("up", timeout=1800)
        self.assertIn("synedara-engine", self.run_cli("status").stdout)
        self.api().health()

    def test_21_console_on_another_port_and_over_https(self):
        """SYN-30: a new Console port is served after its restart; then HTTPS with a self-signed pair; then back."""
        import ssl
        import urllib.request
        before = self.port("SYNEDARA_CONSOLE_PORT")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free = probe.getsockname()[1]
        try:
            self.run_cli("configure", "--set", f"SYNEDARA_CONSOLE_PORT={free}", timeout=1800)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{free}/login", timeout=30) as resp:
                self.assertEqual(resp.status, 200)
            cert, key = self.workdir / "console.crt", self.workdir / "console.key"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                            "/CN=localhost", "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True,
                           timeout=120)
            key.chmod(0o600)
            self.run_cli("configure", "--set", "SYNEDARA_CONSOLE_TLS=on", "--set", f"SYNEDARA_CONSOLE_TLS_CERT={cert}",
                         "--set", f"SYNEDARA_CONSOLE_TLS_KEY={key}", timeout=1800)
            context = ssl.create_default_context(cafile=str(cert))
            context.check_hostname = False
            with urllib.request.urlopen(f"https://127.0.0.1:{free}/login", context=context, timeout=30) as resp:
                self.assertEqual(resp.status, 200)
        finally:
            self.run_cli("configure", "--set", "SYNEDARA_CONSOLE_TLS=off", "--set", f"SYNEDARA_CONSOLE_PORT={before}",
                         check=False, timeout=1800)

    def test_23_hooks_name_node_when_it_is_not_on_path(self):
        """SYN-57: with Node only under nvm and not on PATH, the official installer writes Node's absolute path into
        the agent's hooks and MCP entry, so an agent started without the shell's PATH runs them."""
        npx = shutil.which("npx")
        node = str(Path(npx).parent / "node")
        if not Path(npx).resolve().name == "npx-cli.js":
            self.skipTest(f"{npx} is not npm's npx-cli.js")
        home = self.workdir / "client-home-nvm"
        home.mkdir()
        bare = {k: v for k, v in os.environ.items() if k != "PATH"}
        bare["PATH"] = os.pathsep.join(d for d in ("/usr/local/bin", "/usr/bin", "/bin")
                                       if not Path(d, "node").exists())
        enroll, code, port = self.enrollment()
        client = subprocess.run([sys.executable, str(REPO / "plugin" / "public" / "synedara-client"), "--home",
                                 str(home), "--npx", npx, "connect", "--server", self.lan(), "--code", code,
                                 "--enroll-port", port, "--agents", "codex"], text=True, capture_output=True,
                                timeout=900, env=bare)
        enroll.wait(30)
        self.assertEqual(client.returncode, 0, client.stdout + client.stderr)
        hooks = json.loads((home / ".codex" / "hooks.json").read_text())
        commands = {h["command"].split()[0] for events in hooks["hooks"].values() for e in events for h in e["hooks"]}
        self.assertEqual(commands, {node})
        self.assertIn(f'command = "{node}"', (home / ".codex" / "config.toml").read_text())

    @unittest.skipUnless(os.environ.get("SYNEDARA_TEST_LIVE_SCHEDULE") == "1",
                         "schedule case: set SYNEDARA_TEST_LIVE_SCHEDULE=1 (it writes the crontab: ask the owner)")
    def test_22_the_schedule_in_the_crontab(self):
        """SYN-28: turning the schedule on writes its three lines for this runtime; off removes them."""
        def lines():
            text = subprocess.run(["crontab", "-l"], text=True, capture_output=True, timeout=120).stdout
            return [line for line in text.splitlines() if line.endswith(f"# synedara-managed {self.runtime}")]
        self.run_cli("schedule", "install", timeout=600)
        self.assertEqual(len(lines()), 3)
        self.run_cli("schedule", "remove", timeout=600)
        self.assertEqual(lines(), [])

    def test_15_engine_provider_list(self):
        """Phase 7.3: the provider list comes from the pinned engine image itself."""
        rows = json.loads(self.run_cli("llm", "providers").stdout)
        names = {r["name"] for r in rows}
        self.assertTrue({"openai", "ollama", "none", "openai-codex"} <= names, names)
        self.assertFalse(next(r for r in rows if r["name"] == "ollama")["requires_key"])


AI_BANKS = [
    {"id": "synedara-test-ai", "mission": "Test bank for the ai=on cases",
     "template": {"version": "1", "mental_models": [
         {"id": "synedara-test-overview", "name": "Overview", "source_query": "What does this bank hold?",
          "max_tokens": 512}]}},
    {"id": "synedara-test-manual", "mission": "", "page_trigger": "manual"},
]


@unittest.skipUnless(MODE == "ai", "live ai=on test: set SYNEDARA_TEST_LIVE=1 and SYNEDARA_TEST_LIVE_LLM_ENV")
class LiveAiOnTest(_LiveInstall):
    """Phase 6 behaviour that needs a working LLM, on an ai=on, access=local test install."""

    @classmethod
    def setUpClass(cls):
        provider = os.environ.get("SYNEDARA_TEST_LIVE_LLM_PROVIDER")
        if not provider:
            raise AssertionError("SYNEDARA_TEST_LIVE_LLM_PROVIDER is not set (the provider of the --llm-env file)")
        cls.workdir = Path(tempfile.mkdtemp(prefix="synedara-live-ai-"))
        cls.runtime = cls.workdir / "runtime"
        banks = cls.workdir / "banks.json"
        banks.write_text(json.dumps(AI_BANKS))
        login = os.environ.get("SYNEDARA_TEST_LIVE_CODEX_LOGIN")
        cls.install_out = cls.run_cli(
            "install", "--no-schedule", "--banks-file", str(banks), "--set", "SYNEDARA_AI=on",
            "--set", f"SYNEDARA_LLM_PROVIDER={provider}", "--set", "SYNEDARA_LAN_URL=http://127.0.0.1:8750",
            "--llm-env", LLM_ENV, *(["--codex-login", login] if login else []), timeout=3600).stdout

    def test_00_install_verified_the_empty_bank_through_the_llm(self):
        """SYN-37: with AI on, the install's store-and-recall check passes on an empty bank and leaves no
        test document behind."""
        from synedara_cli.lifecycle import CHECK_DOCUMENT
        from synedara_cli.util import SynedaraError
        self.assertIn("bank synedara-test-ai: empty; store and recall OK", self.install_out)
        with self.assertRaisesRegex(SynedaraError, "HTTP 404"):
            self.api().get_document("synedara-test-ai", CHECK_DOCUMENT)

    def test_00_fetch_models_lists_the_configured_model(self):
        """SYN-49 AC-9: the provider's own model list, asked from this server with the live credential, holds
        the configured model."""
        from synedara_cli import models
        provider = os.environ["SYNEDARA_TEST_LIVE_LLM_PROVIDER"]
        if models.listing(provider) is None:
            self.skipTest(f"{provider} has no model list the Console can ask")
        llm = read_env(Path(LLM_ENV))
        listed = models.fetch(provider, llm.get("HINDSIGHT_API_LLM_API_KEY", ""),
                              llm.get("HINDSIGHT_API_LLM_BASE_URL", ""))
        self.assertIn(llm["HINDSIGHT_API_LLM_MODEL"], [m["id"] for m in listed])

    def test_01_mental_models_from_the_template(self):
        """Phase 6.1: a template's mental model is created, a re-apply changes nothing and reports no
        difference (the upstream trigger form compares equal), and a mental model the file does not name is
        kept."""
        api = self.api()
        live = api.export_bank("synedara-test-ai")
        self.assertEqual([m["id"] for m in live["mental_models"]], ["synedara-test-overview"])
        self.assertIn("bank synedara-test-ai: unchanged", self.run_cli("configure").stdout)
        self.assertNotIn("bank synedara-test-ai: mental_model", self.run_cli("check", check=False).stdout)
        api.import_bank("synedara-test-ai", {"version": "1", "mental_models": [
            {"id": "synedara-test-live-only", "name": "Live only", "source_query": "Anything?", "max_tokens": 512}]})
        out = self.run_cli("configure").stdout
        self.assertIn("mental models not in the banks file (kept): synedara-test-live-only", out)
        self.assertEqual(sorted(m["id"] for m in api.export_bank("synedara-test-ai")["mental_models"]),
                         ["synedara-test-live-only", "synedara-test-overview"])

    @unittest.skipUnless(os.environ.get("SYNEDARA_TEST_LIVE_CODEX_LOGIN"),
                         "Codex login case: set SYNEDARA_TEST_LIVE_CODEX_LOGIN (with provider openai-codex)")
    def test_02_codex_login_inside_the_engine(self):
        """Phase 6.2: the imported login is mounted where HINDSIGHT_API_LLM_CODEX_HOME points, owned by the
        engine user at 0600, and the directory is writable for the token rotation."""
        probe = subprocess.run(["docker", "exec", "synedara-engine", "sh", "-c",
                                'printf "%s\\n" "$HINDSIGHT_API_LLM_CODEX_HOME"; '
                                'stat -c "%u %a" "$HINDSIGHT_API_LLM_CODEX_HOME/auth.json"; '
                                'test -w "$HINDSIGHT_API_LLM_CODEX_HOME" && echo writable'],
                               text=True, capture_output=True, timeout=60)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout.split("\n")[:3], ["/home/hindsight/.synedara-codex", "1000 600", "writable"])

    @unittest.skipUnless(os.environ.get("SYNEDARA_TEST_LIVE_CODEX_LOGIN"),
                         "Codex login case: set SYNEDARA_TEST_LIVE_CODEX_LOGIN (with provider openai-codex)")
    def test_02_a_failover_members_codex_login_reaches_the_engine(self):
        """SYN-48 AC-7: a member's own login is mounted where its HINDSIGHT_API_LLM_1_CODEX_HOME points."""
        login = os.environ["SYNEDARA_TEST_LIVE_CODEX_LOGIN"]
        model = read_env(Path(LLM_ENV)).get("HINDSIGHT_API_LLM_MODEL", "")
        self.run_cli("configure", "--codex-login", f"1={login}", "--llm-setting",
                     "HINDSIGHT_API_LLM_1_PROVIDER=openai-codex", "--llm-setting", f"HINDSIGHT_API_LLM_1_MODEL={model}",
                     "--llm-setting", 'HINDSIGHT_API_LLM_STRATEGY={"mode":"failover"}', timeout=1800)
        probe = subprocess.run(["docker", "exec", "synedara-engine", "sh", "-c",
                                'printf "%s\\n" "$HINDSIGHT_API_LLM_1_CODEX_HOME"; '
                                'stat -c "%u %a" "$HINDSIGHT_API_LLM_1_CODEX_HOME/auth.json"'],
                               text=True, capture_output=True, timeout=60)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout.split("\n")[:2], ["/home/hindsight/.synedara-codex-1", "1000 600"])

    def test_03_guard_on_real_pages(self):
        """Phase 6.4: guard moves a page that refreshes after consolidation to its staggered nightly minute,
        and sets every page of a `page_trigger: manual` bank to no schedule."""
        from synedara_cli import operations
        from synedara_cli.settings import Install
        api = self.api()
        created = {}
        for bank, name, trigger in (("synedara-test-ai", "synedara-test-busy", {"refresh_after_consolidation": True}),
                                    ("synedara-test-manual", "synedara-test-scheduled", {"refresh_cron": "0 2 * * *"})):
            page = api.request("POST", f"/v1/default/banks/{bank}/knowledge-base/pages",
                               {"name": name, "source_query": "What does this bank hold?", "trigger": trigger})[1]
            created[bank] = page["mental_model_id"]
        guard = self.run_cli("guard", check=False)
        self.assertEqual(guard.returncode, 1, guard.stdout + guard.stderr)  # the busy page is a finding
        self.assertIn(f"FINDING bank synedara-test-ai page {created['synedara-test-ai']}", guard.stdout)
        self.assertIn(f"POLICY bank synedara-test-manual page {created['synedara-test-manual']}", guard.stdout)
        settings = Install(self.runtime).settings()
        pages = {p["id"]: p.get("trigger") or {} for p in api.list_pages("synedara-test-ai")}
        busy = pages[created["synedara-test-ai"]]
        self.assertIs(busy.get("refresh_after_consolidation"), False)
        self.assertEqual(busy.get("refresh_cron"), operations.staggered_cron(
            settings["SYNEDARA_GUARD_NIGHTLY_CRON"], settings["SYNEDARA_GUARD_RESET_WINDOW_MINUTES"],
            "synedara-test-ai", created["synedara-test-ai"]))
        manual = {p["id"]: p.get("trigger") or {} for p in api.list_pages("synedara-test-manual")}
        scheduled = manual[created["synedara-test-manual"]]
        self.assertFalse(scheduled.get("refresh_cron"))
        self.assertFalse(scheduled.get("refresh_after_consolidation"))

    def test_05_an_ai_change_recreates_only_the_engine(self):
        """Phase 7.4: a model change through configure (the AI page's path) recreates the engine and nothing else."""
        def started(name):
            return subprocess.run(["docker", "inspect", "--format", "{{.State.StartedAt}}", name], text=True,
                                  capture_output=True, check=True, timeout=120).stdout.strip()
        before = {n: started(n) for n in ("synedara-gateway", "synedara-embeddings", "synedara-engine")}
        llm = read_env(self.runtime / "engine-llm.env")
        self.run_cli("configure", "--llm-setting", f"HINDSIGHT_API_LLM_MODEL={llm.get('HINDSIGHT_API_LLM_MODEL', '')}x")
        self.run_cli("configure", "--llm-setting", f"HINDSIGHT_API_LLM_MODEL={llm.get('HINDSIGHT_API_LLM_MODEL', '')}")
        after = {n: started(n) for n in before}
        self.assertEqual(after["synedara-gateway"], before["synedara-gateway"])
        self.assertEqual(after["synedara-embeddings"], before["synedara-embeddings"])
        self.assertNotEqual(after["synedara-engine"], before["synedara-engine"])
        self.assertEqual(self.run_cli("llm", "verify", check=False).returncode, 0)
        self.assertTrue((self.runtime / "llm-verification.json").exists())

    def test_06_start_verification_alert(self):
        """Phase 8: a model the provider refuses fails the engine's start verification; the watch reads it from the
        engine's log and opens an alert; with the model restored, the engine's new start clears it."""
        llm = read_env(self.runtime / "engine-llm.env")
        model = llm.get("HINDSIGHT_API_LLM_MODEL", "")
        self.run_cli("configure", "--llm-setting", f"HINDSIGHT_API_LLM_MODEL={model}-synedara-test-missing")
        try:
            self.run_cli("alerts", "watch")
            state = json.loads((self.runtime / "alerts.json").read_text())
            self.assertTrue([a for a in state["alerts"].values() if a["reason"] == "startup"], state)
            self.assertIn("LLM primary", self.run_cli("check", check=False).stdout)
        finally:
            self.run_cli("configure", "--llm-setting", f"HINDSIGHT_API_LLM_MODEL={model}")
        self.run_cli("alerts", "watch")
        state = json.loads((self.runtime / "alerts.json").read_text())
        self.assertEqual(state["alerts"], {}, state)

    def test_07_a_healthy_install_verifies_every_llm(self):
        """SYN-11, SYN-21: `check` verifies each configured LLM on the real provider, with no LLM failure; the
        verification rows are recorded; `llm test` passes against the pinned engine image."""
        import re
        out = self.run_cli("check", check=False, timeout=1800).stdout
        self.assertRegex(out, r"(?m)^(OK\s+LLM primary \S+: verified|WARNING\s+LLM primary \S+: quota exhausted)")
        self.assertEqual([line for line in out.splitlines() if line.startswith("FAIL") and " LLM " in line], [])
        rows = json.loads((self.runtime / "llm-verification.json").read_text())["rows"]
        self.assertTrue(rows)
        self.assertTrue(all(r["status"] in ("ok", "quota") for r in rows), rows)
        provider = os.environ["SYNEDARA_TEST_LIVE_LLM_PROVIDER"]
        tested = self.run_cli("llm", "test", "--provider", provider, "--llm-env", LLM_ENV, check=False, timeout=1800)
        self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)
        self.assertTrue(re.search(r"(?m)^(ok|quota)\s+LLM ", tested.stdout), tested.stdout)

    def test_04_mental_model_removed(self):
        """Phase 7.1: a mental model of the banks file is removed from the file and live, with no drift left."""
        from synedara_cli.settings import Install
        self.run_cli("bank", "remove", "synedara-test-ai", "--mental-model", "synedara-test-overview", "--yes")
        live = self.api().export_bank("synedara-test-ai")
        self.assertNotIn("synedara-test-overview", [m["id"] for m in live.get("mental_models") or []])
        entry = next(b for b in Install(self.runtime).banks() if b["id"] == "synedara-test-ai")
        self.assertNotIn("mental_models", entry.get("template", {}))
        fails = [line for line in self.run_cli("check", check=False).stdout.splitlines()
                 if line.startswith("FAIL") and "bank synedara-test-ai:" in line]
        self.assertEqual(fails, [])


@unittest.skipUnless(MODE == "online", "live access=online test: set SYNEDARA_TEST_LIVE=1 and SYNEDARA_TEST_LIVE_ONLINE=1")
class LiveOnlineTest(_LiveInstall):
    """Phase 7.1 with the real Keycloak: an emptied SYNEDARA_DCR_TRUSTED_HOSTS clears the realm's trusted hosts,
    and a changed MCP OAuth user password is set on the existing user (the old one stops working)."""

    @classmethod
    def setUpClass(cls):
        cls.workdir = Path(tempfile.mkdtemp(prefix="synedara-live-online-"))
        cls.runtime = cls.workdir / "runtime"
        banks = cls.workdir / "banks.json"
        banks.write_text(json.dumps(BANKS))
        chosen = cls.workdir / "chosen-secrets.env"  # the logins a person types (SYN-48), as the wizard hands them
        chosen.write_text(f"SYNEDARA_ADMIN_UI_KEY={CHOSEN_ADMIN_KEY}\n"
                          f"SYNEDARA_MCP_OAUTH_USER_PASSWORD={CHOSEN_OAUTH_PASSWORD}\n")
        chosen.chmod(0o600)
        cls.run_cli("install", "--no-schedule", "--banks-file", str(banks), "--secrets-file", str(chosen),
                    "--set", "SYNEDARA_ACCESS=online", "--set", "SYNEDARA_MCP_HOSTNAME=mcp.synedara.test",
                    "--set", "SYNEDARA_AUTH_HOSTNAME=auth.synedara.test",
                    "--set", "SYNEDARA_MCP_URL=https://mcp.synedara.test",
                    "--set", "SYNEDARA_AUTH_URL=https://auth.synedara.test",
                    "--set", "SYNEDARA_AUTH_ADMIN_URL=http://localhost:8752",
                    "--set", "SYNEDARA_MCP_DEFAULT_BANK=synedara-test-a", timeout=3600)

    def kcadm(self, secrets=None):
        from synedara_cli import realm
        from synedara_cli.settings import Install
        from synedara_cli.stack import Stack
        from synedara_cli.util import Runner
        install = Install(self.runtime)
        return realm.Kcadm(Stack(install, Runner()), secrets or install.secrets()), install.settings()["SYNEDARA_REALM"]

    def trusted_hosts(self):
        kc, name = self.kcadm()
        policy_type = "org.keycloak.services.clientregistration.policy.ClientRegistrationPolicy"
        components = kc.json(f"{realm_cli()} get components -r {name} -q type={policy_type}") or []
        policy = next(c for c in components if c.get("providerId") == "trusted-hosts" and c.get("subType") == "anonymous")
        return (policy.get("config") or {}).get("trusted-hosts") or []

    def test_00_the_oauth_user_signs_in_and_the_edge_asks_for_a_token(self):
        """SYN-38: a password grant for the realm user returns a token (no "Account is not fully set up": its
        profile is complete), and the MCP edge, restarted after the new realm, answers /mcp with a token challenge
        through the public listener."""
        from synedara_cli import lifecycle
        from synedara_cli.settings import Install
        login = (f'{realm_cli()} config credentials --server http://localhost:8080 --realm {{realm}} '
                 f'--user synedara-mcp --password "$KC_USER_PASSWORD" --config /tmp/synedara-test-kcadm.config')
        kc, name = self.kcadm()
        done = kc.run(login.format(realm=name), check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        user = kc.json(f"{realm_cli()} get users -r {name} -q username=synedara-mcp "
                       "--fields email,firstName,lastName,emailVerified")[0]
        self.assertTrue(user["email"] and user["firstName"] and user["lastName"] and user["emailVerified"])
        lifecycle.check_mcp_edge(Install(self.runtime).settings(), seconds=60)

    def test_01_trusted_hosts_set_and_cleared(self):
        self.run_cli("configure", "--set", "SYNEDARA_DCR_TRUSTED_HOSTS=assistant.synedara.test")
        self.assertEqual(self.trusted_hosts(), ["assistant.synedara.test"])
        out = self.run_cli("configure", "--set", "SYNEDARA_DCR_TRUSTED_HOSTS=").stdout
        self.assertIn("trusted hosts cleared", out)
        self.assertEqual(self.trusted_hosts(), [])

    def test_01_the_chosen_logins_work(self):
        """SYN-48 AC-7: the admin UI accepts the chosen key (and refuses another); the realm user's password is the
        chosen one (test_00 signs in with it)."""
        self.assertEqual(read_env(self.runtime / "secrets.env")["SYNEDARA_MCP_OAUTH_USER_PASSWORD"],
                         CHOSEN_OAUTH_PASSWORD)
        self.assertEqual(admin_ui_login(self.lan(), CHOSEN_ADMIN_KEY), 200)
        self.assertEqual(admin_ui_login(self.lan(), CHOSEN_ADMIN_KEY + "x"), 401)

    def test_02_oauth_password_rotated(self):
        from synedara_cli.settings import Install
        old = Install(self.runtime).secrets()
        new = self.workdir / "password.env"
        new.write_text("SYNEDARA_MCP_OAUTH_USER_PASSWORD=synedara-test-rotated-password\n")
        new.chmod(0o600)
        self.assertIn("password updated", self.run_cli("configure", "--secrets-file", str(new)).stdout)
        login = (f'{realm_cli()} config credentials --server http://localhost:8080 --realm {{realm}} '
                 f'--user synedara-mcp --password "$KC_USER_PASSWORD" --config /tmp/synedara-test-kcadm.config')
        kc, name = self.kcadm()
        self.assertEqual(kc.run(login.format(realm=name), check=False).returncode, 0)  # the new password signs in
        kc_old, _ = self.kcadm(old)
        self.assertNotEqual(kc_old.run(login.format(realm=name), check=False).returncode, 0)  # the old one no longer


    def test_03_one_trusted_host_removed(self):
        self.run_cli("configure", "--set", "SYNEDARA_DCR_TRUSTED_HOSTS=a.synedara.test,b.synedara.test",
                     "--leave-bank-diff")
        self.assertEqual(sorted(self.trusted_hosts()), ["a.synedara.test", "b.synedara.test"])
        self.run_cli("configure", "--set", "SYNEDARA_DCR_TRUSTED_HOSTS=a.synedara.test", "--leave-bank-diff")
        self.assertEqual(self.trusted_hosts(), ["a.synedara.test"])

    def test_04_new_default_bank_at_the_mcp_edge(self):
        out = self.run_cli("configure", "--set", "SYNEDARA_MCP_DEFAULT_BANK=synedara-test-b", "--leave-bank-diff").stdout
        self.assertIn("MCP edge restarted", out)
        mounted = subprocess.run(["docker", "cp", "synedara-mcp:/etc/agentgateway/config.yaml", "-"],
                                 capture_output=True, timeout=60).stdout  # a tar stream; the image has no shell
        self.assertIn(b"X-Bank-Id: synedara-test-b", mounted)

    def test_05_a_new_port_in_use_is_refused(self):
        import socket
        with socket.socket() as busy:
            busy.bind(("0.0.0.0", 0))
            busy.listen()
            port = str(busy.getsockname()[1])
            done = self.run_cli("configure", "--set", f"SYNEDARA_AUTH_ADMIN_PORT={port}", "--leave-bank-diff",
                                check=False)
        self.assertEqual(done.returncode, 1)
        self.assertIn("in use", done.stderr)
        self.assertNotEqual(self.port("SYNEDARA_AUTH_ADMIN_PORT"), port)  # its settings, defaults included

    def test_06_local_then_online_again(self):
        """SYN-38: an existing install switched to local and back to online gets its realm and user again, the MCP
        edge restarted and answering with a token challenge (configure checks it), and the password kept."""
        password = read_env(self.runtime / "secrets.env")["SYNEDARA_MCP_OAUTH_USER_PASSWORD"]
        self.run_cli("configure", "--set", "SYNEDARA_ACCESS=local", "--leave-bank-diff", timeout=1800)
        self.assertEqual(subprocess.run(["docker", "ps", "-q", "--filter", "name=synedara-mcp"], text=True,
                                        capture_output=True, timeout=120).stdout.strip(), "")
        out = self.run_cli("configure", "--set", "SYNEDARA_ACCESS=online", "--leave-bank-diff", timeout=3600).stdout
        self.assertIn("MCP edge restarted", out)
        self.assertEqual(read_env(self.runtime / "secrets.env")["SYNEDARA_MCP_OAUTH_USER_PASSWORD"], password)
        self.test_00_the_oauth_user_signs_in_and_the_edge_asks_for_a_token()


def realm_cli():
    from synedara_cli.realm import KCADM
    return KCADM


@unittest.skipUnless(MODE == "bare", "live bare install and setup wizard: set SYNEDARA_TEST_LIVE=1 and "
                     "SYNEDARA_TEST_LIVE_BARE=1 (with SYNEDARA_TEST_LIVE_LLM_ENV the wizard turns AI on)")
class LiveBareTest(_LiveInstall):
    """Phase 7.3 on the build host: `install` with no options starts only the Console; the wizard, driven over
    HTTP, completes the install as a job (AI off, local); the install then works."""

    @classmethod
    def setUpClass(cls):
        cls.workdir = Path(tempfile.mkdtemp(prefix="synedara-live-bare-"))
        cls.runtime = cls.workdir / "runtime"
        cls.bare = cls.run_cli("install", timeout=600)

    def test_01_bare_then_wizard(self):
        import http.cookiejar
        import re
        import urllib.parse
        import urllib.request
        self.assertEqual(subprocess.run(["docker", "ps", "-q", "--filter", "name=synedara-engine"], text=True,
                                        capture_output=True, timeout=120).stdout.strip(), "")  # nothing started
        code = re.search(r"[A-Z0-9]{5}(-[A-Z0-9]{5}){3}", self.bare.stdout).group(0)
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        base = self.console()

        def post(path, fields, form_page=None):  # form_page: an action route has no page of its own (POST only)
            page = opener.open(base + (form_page or path), timeout=300).read().decode()
            csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
            return opener.open(urllib.request.Request(base + path, urllib.parse.urlencode(
                {"csrf": csrf, **fields}).encode()), timeout=300)
        post("/setup", {"code": code, "user": "admin", "password": "synedara-live-wizard",
                        "password2": "synedara-live-wizard"})
        ai = {"ai": "off"}
        if LLM_ENV:  # SYN-21, SYN-53: AI on through the wizard, with the engine's own provider list
            provider = os.environ["SYNEDARA_TEST_LIVE_LLM_PROVIDER"]
            post("/wizard/ai/providers", {}, form_page="/wizard/ai")
            for _ in range(1800):
                if f'value="{provider}"' in opener.open(base + "/wizard/ai", timeout=60).read().decode():
                    break
                time.sleep(1)
            llm = read_env(Path(LLM_ENV))
            ai = {"ai": "on", "provider": provider, "model": llm.get("HINDSIGHT_API_LLM_MODEL", ""),
                  "api_key": llm.get("HINDSIGHT_API_LLM_API_KEY", ""),
                  "base_url": llm.get("HINDSIGHT_API_LLM_BASE_URL", ""), "entries": ""}
            if os.environ.get("SYNEDARA_TEST_LIVE_CODEX_LOGIN"):
                ai["codex_auth"] = Path(os.environ["SYNEDARA_TEST_LIVE_CODEX_LOGIN"], "auth.json").read_text()
        for step, fields in (("address", {"lan_url": "http://127.0.0.1:8750"}), ("ai", ai),
                             ("banks", {"banks": "synedara-test-a: Test bank A"}), ("rules", {"rules": ""}),
                             ("access", {"access": "local", "admin_ui_key": CHOSEN_ADMIN_KEY,
                                         "admin_ui_key2": CHOSEN_ADMIN_KEY}),
                             ("schedules", {"schedule": "off", "guard": "30 3 * * *", "check": "0 4 * * *"})):
            post(f"/wizard/{step}", fields)
        job = post("/wizard/summary", {}).geturl().rsplit("/", 1)[-1]
        for _ in range(3600):
            state = json.loads(opener.open(f"{base}/jobs/{job}/events", timeout=60).read().decode())
            if state["status"] != "running":
                break
            time.sleep(1)
        self.assertEqual(state["status"], "ok", state)
        self.assertIn("synedara-test-a", self.run_cli("status").stdout)
        self.assertEqual(admin_ui_login(self.lan(), CHOSEN_ADMIN_KEY), 200)  # SYN-48: the key typed in the wizard
        if LLM_ENV:  # the install verified the bank through the LLM (SYN-37, SYN-53)
            events = json.loads(opener.open(f"{base}/jobs/{job}/events?after=0", timeout=60).read().decode())
            output = "\n".join(e.get("text", "") for e in events["events"])
            self.assertIn("store and recall OK", output)


@unittest.skipUnless(MODE == "terminal", "live terminal setup: set SYNEDARA_TEST_LIVE=1 and SYNEDARA_TEST_LIVE_TERMINAL=1")
class LiveTerminalTest(_LiveInstall):
    """Phase 7.13 on the build host: `install --interactive` in a pseudo-terminal asks the wizard's steps, asks
    a refused answer again, and installs (AI off, local); the install then works."""

    @classmethod
    def setUpClass(cls):
        cls.workdir = Path(tempfile.mkdtemp(prefix="synedara-live-terminal-"))
        cls.runtime = cls.workdir / "runtime"

    def test_01_terminal_setup_installs(self):
        import pty
        answers = ["", "http://127.0.0.1:8750",  # an empty address: refused, asked again
                   "1", "", "synedara-test-a: Test bank A", "", "", "1",
                   CHOSEN_ADMIN_KEY, CHOSEN_ADMIN_KEY, "", "",  # SYN-48: the admin UI key twice, no client keys
                   "2", "y"]
        primary, secondary = pty.openpty()
        process = subprocess.Popen([*CLI, "--runtime-dir", str(self.runtime), "install", "--interactive"],
                                   stdin=secondary, stdout=secondary, stderr=secondary, close_fds=True)
        os.close(secondary)
        timer = threading.Timer(3600, process.kill)
        timer.start()
        self.addCleanup(timer.cancel)
        # Each answer once the setup waits on a prompt (its output ends in ": " and goes quiet), as a person
        # types: a hidden prompt (getpass, TCSAFLUSH) discards answers typed ahead. After the last, end of input.
        output, pending = bytearray(), list(answers)
        while True:
            ready, _, _ = select.select([primary], [], [], 0.5)
            if not ready:
                if output.endswith(b": ") and pending is not None:
                    if pending:
                        os.write(primary, (pending.pop(0) + "\n").encode())
                    else:  # asked once more than answered: end of input, and the check below fails
                        os.write(primary, b"\x04")
                        pending = None
                    output += b"\n"  # this prompt is answered
                continue
            try:
                chunk = os.read(primary, 4096)
            except OSError:  # the terminal closed with the process
                break
            if not chunk:
                break
            output += chunk
        os.close(primary)
        self.assertEqual(process.wait(timeout=3600), 0, output.decode(errors="replace"))
        self.assertEqual(pending, [], "the setup ended before every answer was asked for")
        text = output.decode(errors="replace")
        self.assertIn("Enter the address client machines use", text)
        self.assertIn("synedara-test-a", self.run_cli("status").stdout)
        self.assertFalse((self.runtime / "console" / "terminal-input").exists())
        self.assertNotIn(CHOSEN_ADMIN_KEY, text)  # typed without echo
        self.assertEqual(admin_ui_login(self.lan(), CHOSEN_ADMIN_KEY), 200)


@unittest.skipUnless(MODE == "upgrade", "live upgrade: set SYNEDARA_TEST_LIVE=1 and SYNEDARA_TEST_LIVE_UPGRADE=1")
class LiveUpgradeTest(_LiveInstall):
    """SYN-56 AC-5: an install on the previous release upgrades to the pin through `upgrade`: a backup first, the
    engine migrates its own database, the data stays; per-bank settings the new release adds are a shape
    difference the operator accepts (refused without it, and rolled back)."""

    @classmethod
    def setUpClass(cls):
        cls.workdir = Path(tempfile.mkdtemp(prefix="synedara-live-upgrade-"))
        cls.runtime = cls.workdir / "runtime"
        banks = cls.workdir / "banks.json"
        banks.write_text(json.dumps(BANKS))
        cls.run_cli("install", "--no-schedule", "--banks-file", str(banks), "--set",
                    "SYNEDARA_LAN_URL=http://127.0.0.1:8750", "--set", f"SYNEDARA_ENGINE_IMAGE_OVERRIDE={UPGRADE_FROM}",
                    timeout=3600)

    def engine_image(self):
        return subprocess.run(["docker", "inspect", "--format", "{{.Config.Image}}", "synedara-engine"], text=True,
                              capture_output=True, check=True, timeout=120).stdout.strip()

    def test_01_upgrade_keeps_the_data_and_asks_for_the_new_settings(self):
        from synedara_cli.util import SynedaraError
        pin = read_env(REPO / "stack" / "images.env")["SYNEDARA_ENGINE_IMAGE_PIN"]
        api = self.api()
        api.retain_document("synedara-test-a", {"document_id": "synedara-upgrade-check",
                                                "content": "The upgrade check keeps this sentence."})
        self.assertEqual(self.engine_image(), UPGRADE_FROM)
        self.run_cli("configure", "--set", "SYNEDARA_ENGINE_IMAGE_OVERRIDE=")
        self.assertEqual(self.engine_image(), UPGRADE_FROM)  # only `upgrade` moves the engine
        refused = self.run_cli("upgrade", check=False, timeout=7200)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("rolled back", refused.stdout + refused.stderr)
        self.assertEqual(self.engine_image(), UPGRADE_FROM)
        record = json.loads((self.runtime / "last-upgrade.json").read_text())
        self.assertEqual((record["outcome"], record["counts"]), ("rolled back", []))
        self.assertTrue(record["shape"], "v1.3.0 adds per-bank settings: a shape difference")
        accept = self.workdir / "accept.txt"
        accept.write_text("\n".join(record["shape"]) + "\n")
        self.run_cli("upgrade", "--accept-diff", str(accept), timeout=7200)
        self.assertEqual(self.engine_image(), pin)
        labels = json.loads(subprocess.run(["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", pin],
                                           text=True, capture_output=True, check=True, timeout=120).stdout)
        self.assertEqual(labels["org.opencontainers.image.version"], "1.3.0")
        self.assertIn("The upgrade check keeps this sentence.",
                      json.dumps(api.get_document("synedara-test-a", "synedara-upgrade-check")))
        self.assertIn("submodule and engine image both name v1.3.0", self.run_cli("check", check=False).stdout)
        with self.assertRaisesRegex(SynedaraError, "403"):  # the bank allowlist loads on the new engine
            api.retain("synedara-not-listed", "x", "synedara-upgrade-refused")
        with self.assertRaisesRegex(SynedaraError, "404"):  # knowledge banks stay off
            api.get("/v1/default/knowledge-banks")
