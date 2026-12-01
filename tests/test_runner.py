"""Pure-function tests for soak/runner.py. Run: python3 -m unittest discover tests"""
import os, sys, unittest
from unittest import mock

os.environ.setdefault("FMA_SOAK_TOKEN", "test")  # runner reads a token at import; nothing here calls the API
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "soak"))
import runner  # noqa: E402


class Vcmp(unittest.TestCase):
    def test_trailing_zeros(self):
        self.assertEqual(runner.vcmp("2.42304.2.0", "2.42304.2"), 0)

    def test_numeric_not_lexical(self):
        self.assertEqual(runner.vcmp("1.10", "1.9"), 1)

    def test_prerelease_below_release(self):
        self.assertEqual(runner.vcmp("160.0b2", "160.0"), -1)
        self.assertEqual(runner.vcmp("2.0-rc.1", "2.0"), -1)
        self.assertEqual(runner.vcmp("2.0-alpha", "2.0-beta"), -1)

    def test_prerelease_order(self):
        self.assertEqual(runner.vcmp("160.0b3", "160.0b2"), 1)
        self.assertEqual(runner.vcmp("160.0b2", "159.0"), 1)

    def test_hash_suffix_is_not_a_prerelease(self):
        self.assertEqual(runner.vkey("1.3.6.1921.g7086c071a617")[1], (4, 0))

    def test_words_are_not_prereleases(self):
        self.assertEqual(runner.vcmp("1.0 (build 5)", "1.0 (build 5)"), 0)


class SameVersion(unittest.TestCase):
    def test_trailing_build_number_is_the_pinned_version(self):
        self.assertTrue(runner.same_version("8.37.2.1", "8.37.2"))
        self.assertTrue(runner.same_version("8.37.2", "8.37.2"))

    def test_a_different_build_is_not(self):
        # #56873: the stored file held the newest build under the older label
        self.assertFalse(runner.same_version("8.38.4", "8.37.2"))
        self.assertFalse(runner.same_version("8.37.21", "8.37.2"))


class Scrub(unittest.TestCase):
    def setUp(self):
        runner.SCRUB_NAMES.clear()

    def test_mac_and_windows_paths(self):
        self.assertEqual(runner.scrub("/Users/jane/Library/x"), "/Users/<user>/Library/x")
        self.assertEqual(runner.scrub(r"C:\Users\Jane Doe\AppData\Local\Figma"), r"C:\Users\<user>\AppData\Local\Figma")
        self.assertEqual(runner.scrub("/Users/Shared/x"), "/Users/Shared/x")

    def test_scrub_before_slicing(self):
        out = "x" * 50 + "/Users/jsmith1/Library/Cookies/org.app"
        tail = runner.scrub(out)[-40:]
        self.assertNotIn("jsmith1", tail)

    def test_prose(self):
        for line in ("Restarting Chrome for user: jsmith1", "for user 'jsmith1'", "Console user: jsmith1 (uid 501)",
                     "Assigned ownership of Claude.app to 'jsmith1' so Claude can auto-update."):
            self.assertNotIn("jsmith1", runner.scrub(line), line)

    def test_learned_name_replaced_elsewhere(self):
        runner.scrub("/Users/jsmith1/Library")
        self.assertEqual(runner.scrub("owner jsmith1 ok"), "owner <user> ok")
        self.assertEqual(runner.scrub("com.jsmith1x.app"), "com.jsmith1x.app")

    def test_scrub_all_nested(self):
        rec = {"context": {"install_locations": [r"C:\Users\brayan-x\AppData\Local\Figma"]}, "n": 3, "ok": None}
        self.assertEqual(runner.scrub_all(rec),
                         {"context": {"install_locations": [r"C:\Users\<user>\AppData\Local\Figma"]}, "n": 3, "ok": None})


class Helpers(unittest.TestCase):
    def test_sql_str(self):
        self.assertEqual(runner.sql_str("/Applications/Jane's App.app"), "'/Applications/Jane''s App.app'")

    def test_norm_ignores_numbers(self):
        a = {"shape": "install", "msg": "timed out after 1800 s (pid 4411)"}
        b = {"shape": "install", "msg": "timed out after 1801 s (pid 9)"}
        self.assertEqual(runner.norm(a), runner.norm(b))
        self.assertNotEqual(runner.norm(a), runner.norm({"shape": "S3", "msg": a["msg"]}))



class ReplacePreexisting(unittest.TestCase):
    def setUp(self):
        cfg = {"hosts": {"windows": [629, 635]},
               "replace_preexisting": {"enabled": True, "except_hosts": [635], "keep": ["fleet-desktop/windows"],
                                       "allow": {"_doc": "x", "635": ["7-zip/windows"]}}}
        p = mock.patch.dict(runner.CFG, cfg)
        p.start()
        self.addCleanup(p.stop)

    def test_ordinary_soak_host_replaces(self):
        self.assertTrue(runner.replaces_preexisting("vlc/windows", 629))
        self.assertFalse(runner.restores_preexisting(629))

    def test_except_host_only_for_allowed_apps_and_restores(self):
        self.assertTrue(runner.replaces_preexisting("7-zip/windows", 635))
        self.assertFalse(runner.replaces_preexisting("vlc/windows", 635))
        self.assertTrue(runner.restores_preexisting(635))

    def test_keep_wins(self):
        self.assertFalse(runner.replaces_preexisting("fleet-desktop/windows", 629))

    def test_not_a_soak_host(self):
        self.assertFalse(runner.replaces_preexisting("7-zip/windows", 228))


class Restore(unittest.TestCase):
    def rec(self):
        return {"slug": "7-zip/windows", "host": 635, "title_id": 9, "restore_after": True}

    def run_restore(self, present, status):
        calls = []
        def install(host, tid, rec, label):
            calls.append((host, tid, label))
            rec[f"{label}_status"] = status
        with mock.patch.object(runner, "present", lambda h, q: present), mock.patch.object(runner, "install", install), \
             mock.patch.object(runner, "queue_idle", lambda h: True), \
             mock.patch.object(runner, "catalog_manifest", lambda s: {"versions": [{"queries": {"exists": "q"}}]}):
            r = self.rec()
            runner.restore(r)
        return r, calls

    def test_reinstalls_when_the_app_is_gone(self):
        r, calls = self.run_restore(False, "installed")
        self.assertEqual(calls, [(635, 9, "restore_install")])
        self.assertEqual(r["restore_install_status"], "installed")

    def test_leaves_it_when_already_back(self):
        r, calls = self.run_restore(True, "installed")
        self.assertEqual(calls, [])
        self.assertEqual(r["restore_install_status"], "already on host")


if __name__ == "__main__":
    unittest.main()


class StaleInventoryDisruption(unittest.TestCase):
    """A host whose software inventory is stuck makes every app look undetected (858, 2026-11-19)."""
    def setUp(self):
        runner.HOST_OFFLINE_SEEN.clear()

    def rec(self, start_sw, end_sw, seen="2026-11-19T20:00:00Z"):
        snap = lambda sw: {"status": "online", "seen": seen, "restarted": "2026-11-19T16:37:15Z", "software_updated": sw}
        return {"host_at_start": snap(start_sw), "host_at_end": snap(end_sw), "first_install_status": "installed"}

    def test_frozen_for_hours_is_a_disruption(self):
        why = runner.disruption(self.rec("2026-11-19T14:31:35Z", "2026-11-19T14:31:35Z"))
        self.assertEqual(why, ["software inventory frozen since 2026-11-19T14:31:35Z"])

    def test_inventory_that_moved_during_the_cycle_is_fine(self):
        self.assertEqual(runner.disruption(self.rec("2026-11-19T14:31:35Z", "2026-11-19T19:58:00Z")), [])

    def test_recent_unchanged_inventory_is_fine(self):
        self.assertEqual(runner.disruption(self.rec("2026-11-19T19:30:00Z", "2026-11-19T19:30:00Z")), [])

    def test_missing_field_is_ignored(self):
        self.assertEqual(runner.disruption(self.rec(None, None)), [])

    def test_cycle_that_installed_nothing_is_not_blamed_on_the_host(self):
        r = self.rec("2026-11-19T14:31:35Z", "2026-11-19T14:31:35Z")
        r["first_install_status"] = None
        self.assertEqual(runner.disruption(r), [])


class Build(unittest.TestCase):
    """Fleet 5 removed the public root /version (410); build() asks the API and keeps the answer on the results branch."""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        p = mock.patch.object(runner, "BUILD_FILE", os.path.join(self.dir, "state", "fleet-build.json"))
        p.start()
        self.addCleanup(p.stop)

    def test_api_answer_is_returned_and_saved(self):
        with mock.patch.object(runner, "api", return_value=(200, {"version": "5.0.0-rc.1", "revision": "25457173c7dc630f"})) as api:
            self.assertEqual(runner.build(), "5.0.0-rc.1 (25457173c7)")
        self.assertEqual(api.call_args[0][:2], ("GET", "/version"))
        import json
        saved = json.load(open(runner.BUILD_FILE))
        self.assertEqual((saved["version"], saved["revision"]), ("5.0.0-rc.1", "25457173c7dc630f"))

    def test_without_a_working_token_the_saved_build_is_used(self):
        with mock.patch.object(runner, "api", return_value=(200, {"version": "5.0.0-rc.1", "revision": "25457173c7dc630f"})):
            runner.build()
        with mock.patch.object(runner, "api", return_value=(401, {"message": "Authentication required"})):
            self.assertEqual(runner.build(), "5.0.0-rc.1 (25457173c7)")

    def test_no_answer_and_nothing_saved_raises(self):
        with mock.patch.object(runner, "api", return_value=(410, {"message": "Gone"})):
            with self.assertRaises(RuntimeError):
                runner.build()


class FmaTrash(unittest.TestCase):
    """FMA macOS uninstalls move app data to the console user's Trash; 865 filled up with it (2026-11-29)."""

    def test_pattern_matches_only_the_uninstall_scripts_names(self):
        import re
        rx = re.compile(runner.FMA_TRASH_RE + "$")
        for name in ("com.postmanlabs.mac.ShipIt_2026-11-28-1795832359_99163", "Postman_2026-11-28-1795832359_99163_2",
                     "net.whatsapp.WhatsApp_2026-11-24-1795526617_28361_1"):
            self.assertTrue(rx.match("/Users/admin/.Trash/" + name), name)
        for name in ("My Photos", "report_final.pdf", "notes_2026-11-22.txt", "backup_2026-11-22"):
            self.assertFalse(rx.match("/Users/admin/.Trash/" + name), name)

    def test_script_keeps_recent_items_and_nul_separators(self):
        s = runner.trash_sweep_script(60)
        self.assertIn("-cmin +60", s)
        self.assertIn("tr -cd '\\0'", s)
        self.assertNotIn("\x00", s)

    def test_refetch_only_when_something_went(self):
        with mock.patch.object(runner, "run_script", return_value={"output": "swept 12 4021\n"}), \
             mock.patch.object(runner, "api", return_value=(200, {})) as api:
            self.assertEqual(runner.empty_fma_trash(865), (12, 4021))
        api.assert_called_once_with("POST", "/hosts/865/refetch")
        with mock.patch.object(runner, "run_script", return_value={"output": "swept 0 0\n"}), \
             mock.patch.object(runner, "api") as api:
            self.assertEqual(runner.empty_fma_trash(865), (0, 0))
        api.assert_not_called()

    def test_off_switch(self):
        with mock.patch.dict(runner.CFG, {"trash": {"sweep": False}}), mock.patch.object(runner, "run_script") as rs:
            self.assertIsNone(runner.empty_fma_trash(865))
        rs.assert_not_called()
