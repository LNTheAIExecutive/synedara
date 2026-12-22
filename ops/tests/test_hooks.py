"""The push gate never runs live cases (SYN-46 AC-4): the pre-push hook clears every SYNEDARA_TEST_LIVE* variable and
marks its run, and test_live goes live only outside that mark."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".githooks" / "pre-push"


class PrePushTest(unittest.TestCase):
    def live_flag(self, env):
        code = "import ops.tests.test_live as t; print(t.LIVE)"
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, text=True, capture_output=True, timeout=60,
                                env={**{k: v for k, v in os.environ.items() if not k.startswith("SYNEDARA_")}, **env,
                                     "PYTHONPATH": str(ROOT / "ops")})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_live_cases_never_run_under_the_hook(self):
        self.assertEqual(self.live_flag({"SYNEDARA_TEST_LIVE": "1"}), "True")
        self.assertEqual(self.live_flag({"SYNEDARA_TEST_LIVE": "1", "SYNEDARA_PRE_PUSH": "1"}), "False")

    def test_the_hook_clears_the_live_switches_and_marks_its_run(self):
        text = HOOK.read_text()
        self.assertIn("export SYNEDARA_PRE_PUSH=1", text)
        clear = text.index("unset")
        self.assertLess(clear, text.index("unittest discover"))
        probe = subprocess.run(["bash", "-c", text[:text.index("if [ -d ops/tests ]")] + "env"], cwd=ROOT, text=True,
                               capture_output=True, timeout=60,
                               env={**os.environ, "SYNEDARA_TEST_LIVE": "1", "SYNEDARA_TEST_LIVE_ONLINE": "1"})
        self.assertEqual(probe.returncode, 0, probe.stderr)
        names = [line.split("=", 1)[0] for line in probe.stdout.splitlines()]
        self.assertFalse([n for n in names if n.startswith("SYNEDARA_TEST_LIVE")], names)
        self.assertIn("SYNEDARA_PRE_PUSH", names)


if __name__ == "__main__":
    unittest.main()
