"""Tests for runner.after_cycle: the per-app host script run after a cycle (Chrome's orphaned MSI registration on
Windows on ARM). Run: python3 -m unittest discover tests"""
import os, sys, unittest
from unittest import mock

os.environ.setdefault("FMA_SOAK_TOKEN", "test")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "soak"))
import runner  # noqa: E402

CONF = {"google-chrome/windows": {"script": "soak/cleanup-chrome-orphan.ps1", "hosts": [629, 863, 864]}}


class AfterCycle(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.dict(runner.CFG, {"after_cycle_scripts": CONF}),
                  mock.patch.object(runner, "catalog_manifest", lambda s: {"versions": [{"queries": {"exists": "q"}}]})):
            p.start(); self.addCleanup(p.stop)
        self.state = {"harness_installed": {"google-chrome/windows@863": "x", "other/windows@863": "y"}}
        self.saved = []
        for name, fn in (("load_state", lambda h: self.state), ("save_state", lambda s, h: self.saved.append(h))):
            p = mock.patch.object(runner, name, fn); p.start(); self.addCleanup(p.stop)

    def rec(self, slug="google-chrome/windows", host=863, tid=True):
        r = {"slug": slug, "host": host}
        if tid:
            r["title_id"] = 1
        return r

    def test_runs_cleans_and_clears_state(self):
        rs = mock.Mock(return_value={"exit_code": 0, "output": "done"})
        with mock.patch.object(runner, "run_script", rs), mock.patch.object(runner, "present", return_value=False):
            r = self.rec(); runner.after_cycle(r)
        self.assertIn("$ProductCode", rs.call_args[0][1])
        self.assertEqual(r["after_cycle_script"]["exit_code"], 0)
        self.assertEqual(self.state["harness_installed"], {"other/windows@863": "y"})
        self.assertEqual(self.saved, [863])

    def test_still_present_keeps_state(self):
        with mock.patch.object(runner, "run_script", return_value={"exit_code": 0, "output": ""}), \
             mock.patch.object(runner, "present", return_value=True):
            r = self.rec(); runner.after_cycle(r)
        self.assertIn("google-chrome/windows@863", self.state["harness_installed"])
        self.assertEqual(self.saved, [])

    def test_nonzero_exit_keeps_state(self):  # 3 = chrome.exe is really there
        pr = mock.Mock()
        with mock.patch.object(runner, "run_script", return_value={"exit_code": 3, "output": "chrome.exe is installed"}), \
             mock.patch.object(runner, "present", pr):
            r = self.rec(); runner.after_cycle(r)
        pr.assert_not_called()
        self.assertEqual(r["after_cycle_script"]["exit_code"], 3)
        self.assertIn("google-chrome/windows@863", self.state["harness_installed"])

    def test_skips_other_hosts_apps_and_skipped_cycles(self):
        rs = mock.Mock()
        with mock.patch.object(runner, "run_script", rs):
            for r in (self.rec(host=861), self.rec(slug="figma/windows"), self.rec(tid=False)):
                runner.after_cycle(r)
                self.assertNotIn("after_cycle_script", r)
        rs.assert_not_called()

    def test_error_never_raises(self):
        with mock.patch.object(runner, "run_script", side_effect=RuntimeError("boom")):
            r = self.rec(); runner.after_cycle(r)
        self.assertIn("boom", r["after_cycle_script"]["error"])


if __name__ == "__main__":
    unittest.main()
