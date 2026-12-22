"""The live suite's own harness, without Docker (SYN-46 AC-3): a class whose setup fails part way is torn down when
teardown is asked for, and a failed teardown is reported with its reason."""
import contextlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import test_live


class HarnessTest(unittest.TestCase):
    def make(self, setup_fails, uninstall_code=0, installed=True):
        calls = []
        tmp = tempfile.mkdtemp(prefix="synedara-harness-")

        class Probe(test_live._LiveInstall):
            @classmethod
            def setUpClass(cls):
                cls.workdir = Path(tmp)
                cls.runtime = cls.workdir / "runtime"
                if installed:  # an install saves its settings before it starts anything (lifecycle.py)
                    cls.runtime.mkdir()
                    (cls.runtime / "settings.env").write_text("")
                if setup_fails:
                    raise RuntimeError("the install stopped half way")

            @classmethod
            def run_cli(cls, *args, check=True, timeout=1800):
                calls.append(args)
                return SimpleNamespace(returncode=uninstall_code, stdout="out", stderr="the reason")
        return Probe, calls, tmp

    def test_a_failed_setup_is_torn_down_when_asked(self):
        probe, calls, tmp = self.make(setup_fails=True)
        with mock.patch.dict(os.environ, {"SYNEDARA_TEST_LIVE_TEARDOWN": "1"}):
            with self.assertRaisesRegex(RuntimeError, "half way"):
                probe.setUpClass()
        self.assertEqual(calls, [("uninstall", "--yes", "--purge", "--i-know")])
        self.assertFalse(Path(tmp).exists())

    def test_a_setup_that_installed_nothing_is_only_removed(self):
        # The terminal setup stopped before its install: `uninstall` would refuse "no install" and fail the run.
        probe, calls, tmp = self.make(setup_fails=True, installed=False)
        with mock.patch.dict(os.environ, {"SYNEDARA_TEST_LIVE_TEARDOWN": "1"}):
            with self.assertRaisesRegex(RuntimeError, "half way"):
                probe.setUpClass()
        self.assertEqual(calls, [])
        self.assertFalse(Path(tmp).exists())

    def test_a_failed_teardown_is_reported_and_its_files_kept(self):
        probe, calls, tmp = self.make(setup_fails=False, uninstall_code=3)
        probe.setUpClass()
        with mock.patch.dict(os.environ, {"SYNEDARA_TEST_LIVE_TEARDOWN": "1"}):
            with self.assertRaisesRegex(AssertionError, r"(?s)failed \(exit 3\).*the reason"):
                probe.tearDownClass()
        self.assertTrue(Path(tmp).exists())
        shutil.rmtree(tmp)

    def test_without_teardown_the_install_is_named_and_left(self):
        probe, calls, tmp = self.make(setup_fails=True)
        shown = io.StringIO()
        with mock.patch.dict(os.environ, {"SYNEDARA_TEST_LIVE_TEARDOWN": "0"}), contextlib.redirect_stdout(shown):
            with self.assertRaises(RuntimeError):
                probe.setUpClass()
        self.assertEqual(calls, [])
        self.assertIn("live install left running", shown.getvalue())
        shutil.rmtree(tmp)


class ModeTest(unittest.TestCase):
    """One live mode per run: the classes share container names and ports."""

    def mode(self, **env):
        import subprocess
        import sys
        root = Path(__file__).resolve().parents[2]
        clean = {k: v for k, v in os.environ.items() if not k.startswith("SYNEDARA_")}
        result = subprocess.run([sys.executable, "-c", "import ops.tests.test_live as t; print(t.MODE)"], cwd=root,
                                text=True, capture_output=True, timeout=60,
                                env={**clean, **env, "PYTHONPATH": str(root / "ops")})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_modes(self):
        live = {"SYNEDARA_TEST_LIVE": "1"}
        self.assertEqual(self.mode(), "None")
        self.assertEqual(self.mode(**live), "install")
        self.assertEqual(self.mode(**live, SYNEDARA_TEST_LIVE_LLM_ENV="x"), "ai")
        self.assertEqual(self.mode(**live, SYNEDARA_TEST_LIVE_BARE="1", SYNEDARA_TEST_LIVE_LLM_ENV="x"), "bare")
        self.assertEqual(self.mode(**live, SYNEDARA_TEST_LIVE_ONLINE="1", SYNEDARA_TEST_LIVE_UPGRADE="1"), "conflict")


if __name__ == "__main__":
    unittest.main()
