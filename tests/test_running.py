"""S6 open-app judgement (soak/running.py) against the quit step's output, before and after #59031's force-quit.
Run: python3 -m unittest discover tests"""
import os, sys, unittest

os.environ.setdefault("FMA_SOAK_TOKEN", "test")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "soak"))
import running  # noqa: E402

B = "com.tinyspeck.slackmacgap"
RUNNING = f"Application '{B}' was running; will relaunch after installation."
QUITTING = f"Quitting application '{B}'..."
NOQUIT = f"Application '{B}' did not quit."
LASTERR = "Last quit error: 31:42: execution error: AppleEvent timed out. (-1712)"
T = {"plat": "darwin", "app": "/Applications/Slack.app", "exe": "/Applications/Slack.app/Contents/MacOS/Slack"}

OLD_REFUSED = [RUNNING, QUITTING, NOQUIT]  # the dogfood Slack log, script from before #59031
FORCED = [RUNNING, QUITTING, NOQUIT, LASTERR, f"Stopping application '{B}'...", f"Application '{B}' stopped.",
          f"Application '{B}' relaunched successfully."]
KILLED = [RUNNING, QUITTING, NOQUIT, f"Stopping application '{B}'...",
          f"Application '{B}' didn't stop; forcing it to quit.", f"Application '{B}' stopped."]
FORCE_FAILED = [RUNNING, QUITTING, NOQUIT, LASTERR, f"Stopping application '{B}'...",
                f"Application '{B}' didn't stop; forcing it to quit.", f"Application '{B}' did not stop."]
NO_PROCESS = [RUNNING, QUITTING, NOQUIT, f"Found no process to stop for application '{B}'."]


def judge(lines, status, before=("100",), after=None):
    rec, found = {}, []
    after = [{"pid": "200", "path": T["exe"], "on_disk": "1"}] if after is None else after
    running.judge_open(rec, lambda kind, msg: found.append(msg), T, "k", "reinstall over the open app",
                       set(before), after, status, lines)
    return rec, found


class QuitOutcome(unittest.TestCase):
    def test_polite_quit(self):
        self.assertIsNone(running.quit_outcome([RUNNING, QUITTING, f"Application '{B}' quit successfully."]))

    def test_pre_59031_refusal(self):
        self.assertEqual(running.quit_outcome(OLD_REFUSED), "refused")

    def test_sigterm_and_sigkill_both_count_as_forced(self):
        self.assertEqual(running.quit_outcome(FORCED), "forced")
        self.assertEqual(running.quit_outcome(KILLED), "forced")

    def test_force_failed(self):
        self.assertEqual(running.quit_outcome(FORCE_FAILED), "force_failed")
        self.assertEqual(running.quit_outcome(NO_PROCESS), "force_failed")

    def test_reason(self):
        self.assertIn("(-1712)", running.quit_reason(FORCED))
        self.assertIsNone(running.quit_reason(OLD_REFUSED))


class JudgeOpen(unittest.TestCase):
    def test_old_script_refusal_is_a_note(self):
        rec, found = judge(OLD_REFUSED, "failed_install", after=[{"pid": "100", "path": T["exe"], "on_disk": "1"}])
        self.assertEqual(found, [])
        self.assertIn("no #59031 force-quit", rec["k_running_note"])
        self.assertEqual(rec["k_quit"], "refused")

    def test_forced_install_that_relaunched_is_a_note(self):
        rec, found = judge(FORCED, "installed")
        self.assertEqual(found, [])
        self.assertEqual(rec["k_quit"], "forced")
        self.assertIn("(-1712)", rec["k_running_note"])

    def test_force_quit_failure_is_a_finding(self):
        rec, found = judge(FORCE_FAILED, "failed_install", after=[{"pid": "100", "path": T["exe"], "on_disk": "1"}])
        self.assertEqual(len(found), 1)
        self.assertIn("did not stop", found[0])
        rec, found = judge(NO_PROCESS, "failed_install", after=[{"pid": "100", "path": T["exe"], "on_disk": "1"}])
        self.assertIn("Found no process", found[0])

    def test_forced_but_not_reopened_is_still_56809(self):
        rec, found = judge(FORCED, "installed", after=[])
        self.assertEqual(len(found), 1)
        self.assertIn("#56809", found[0])


if __name__ == "__main__":
    unittest.main()


class WinFindSkipsInstallers(unittest.TestCase):
    """Docker's DisplayIcon is 'Docker Desktop Installer.exe'; the harness held that open as "the app" (861, 2026-11-30)."""

    def test_both_filters_drop_installers(self):
        self.assertIn("'unins|setup|update|install')", running.WIN_FIND)
        self.assertIn("'unins|setup|update|install|crash|helper|elevat'", running.WIN_FIND)

    def test_prefers_the_exe_named_like_the_program(self):
        self.assertIn("$names -contains $_.BaseName", running.WIN_FIND)


class UpgradeReopenClosesTheOldCopy(unittest.TestCase):
    """Aptakube 1.23.0 -> 1.23.1 on 861 (2026-11-30): the installer renamed the running exe (pid 2684 kept running from
    C:\\Config.Msi\\*.rbf). A fresh target for the upgraded app had no exe and no pids, so starts() never saw the old
    copy, opening the app handed off to it, and the check read "doesn't stay open"."""
    EXE = r"C:\Program Files\Aptakube\Aptakube.exe"

    def run_starts(self, t):
        from unittest import mock
        host = {"old": True, "new_pid": None}

        def processes(h, tt):  # what osquery would answer for this target on the host
            if not tt.get("exe"):
                return []
            rows = []
            if host["old"] and "2684" in tt.get("pids", []):
                rows.append({"pid": "2684", "path": r"C:\Config.Msi\1518fb3.rbf", "on_disk": "1", "moved": True})
            if host["new_pid"]:
                rows.append({"pid": host["new_pid"], "path": self.EXE, "on_disk": "1"})
            return rows

        def open_app(h, tt, rec, label):  # a single-instance app hands off to a running old copy instead of starting
            tt["exe"] = self.EXE
            if not host["old"]:
                host["new_pid"] = "3100"
            rec[f"{label}_open"] = {"pids": ["2684"] if host["old"] else ["3100"]}
            return True

        def close_app(h, tt, rec, label):
            if tt.get("exe"):
                host["old"] = False if label.endswith("_old") else host["old"]
            rec[f"{label}_close"] = "0"

        found, rec = [], {}
        with mock.patch.object(running, "processes", processes), mock.patch.object(running, "open_app", open_app), \
                mock.patch.object(running, "close_app", close_app), mock.patch.object(running.time, "sleep"), \
                mock.patch.object(running.R, "run_script", lambda *a, **k: {"raw_output": f"TARGET={self.EXE}\r\n"}):
            running.starts(861, t, rec, lambda kind, msg: found.append(msg), "upgrade_after", "after the upgrade",
                           seen_running=True)
        return rec, found

    def test_old_copy_is_closed_and_the_new_build_reopens(self):
        old = {"plat": "windows", "names": ["Aptakube"], "locations": [], "exe": self.EXE, "pids": ["2684"]}
        t2 = running.after_upgrade("windows", {"names": ["Aptakube"], "install_locations": []}, old)
        self.assertEqual(t2["pids"], ["2684"])
        rec, found = self.run_starts(t2)
        self.assertIn("upgrade_after_old_close", rec)
        self.assertTrue(rec["upgrade_after_starts"])
        self.assertEqual(found, [])

    def test_macos_target_is_unchanged(self):
        ctx = {"path": "/Applications/X.app", "exe": "/Applications/X.app/Contents/MacOS/X"}
        self.assertEqual(running.after_upgrade("darwin", ctx, {"pids": ["1"]}), running.target("darwin", ctx))
