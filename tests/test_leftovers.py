"""leftovers.py diff, with the snapshots faked. Run: python3 -m unittest discover -s tests"""
import json, os, sys, tempfile, unittest

os.environ.setdefault("FMA_SOAK_TOKEN", "test")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "soak"))
import leftovers as L  # noqa: E402


def snaps(*sets):
    """A snap() that answers each phase in turn (None = the host didn't answer)."""
    it = iter(sets)
    return lambda host, plat: (lambda s: None if s is None else set(s))(next(it))


def run(plat, s0, s1, s2, app_gone=True, slug="app/darwin", host=1):
    rec, found = {"slug": slug}, []
    snap = snaps(s0, s1, s2)
    L.start(host, plat, rec, snap)
    L.after_install(host, plat, rec, snap)
    L.finish(host, plat, rec, lambda shape, msg: found.append((shape, msg)), app_gone, snap)
    return rec, found


BASE = ["/Applications/Safari.app", "/Library/Preferences/com.apple.x.plist", "receipt:com.apple.pkg.X"]


class Diff(unittest.TestCase):
    """The diff itself, reporting right after the uninstall (recheck_minutes 0; the Recheck class covers the delay)."""
    def setUp(self):
        L.SNAPS.clear(); L.CARRY.clear(); L.RAW.clear()
        self._rm, L.RECHECK_MINUTES = L.RECHECK_MINUTES, 0

    def tearDown(self):
        L.RECHECK_MINUTES = self._rm

    def test_clean_uninstall_has_no_finding(self):
        rec, found = run("darwin", BASE, BASE + ["/Applications/Foo.app"], BASE)
        self.assertEqual(found, [])
        self.assertEqual(rec["leftovers"]["created"], 1)
        self.assertEqual(rec["leftovers"]["left"], 0)

    def test_daemon_left_behind_is_a_finding(self):
        d = "/Library/LaunchDaemons/com.foo.helper.plist"
        rec, found = run("darwin", BASE, BASE + ["/Applications/Foo.app", d], BASE + [d])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][0], "leftover")
        self.assertIn(d, found[0][1])
        self.assertEqual(rec["leftovers"]["items"], {"launchd": [d]})

    def test_user_data_is_recorded_not_a_finding(self):
        p = "/Library/Application Support/Foo"
        rec, found = run("darwin", BASE, BASE + ["/Applications/Foo.app", p], BASE + [p])
        self.assertEqual(found, [])
        self.assertEqual(rec["leftovers"]["items"], {"data": [p]})

    def test_host_churn_is_ignored(self):
        # removed by something else mid-cycle, or added after the install: neither was created by the install
        rec, found = run("darwin", BASE + ["/Applications/Old.app"], BASE + ["/Applications/Foo.app"],
                         BASE + ["/Applications/Decoy.app"])
        self.assertEqual(found, [])
        self.assertEqual(rec["leftovers"]["left"], 0)

    def test_app_still_there_is_not_double_reported(self):
        a = "/Applications/Foo.app"
        rec, found = run("darwin", BASE, BASE + [a], BASE + [a], app_gone=False)
        self.assertEqual(found, [])  # the S3 / uninstall finding covers it
        self.assertEqual(rec["leftovers"]["items"], {"app": [a]})

    def test_no_answer_turns_the_check_off(self):
        rec, found = run("darwin", BASE, None, BASE)
        self.assertEqual(found, [])
        self.assertFalse(rec["leftovers"]["ok"])
        self.assertIn("snapshot 1", rec["leftovers"]["error"])
        self.assertEqual(L.SNAPS, {})

    def test_install_that_failed_skips_the_check(self):
        rec, found = {"slug": "app/darwin"}, []
        snap = snaps(BASE, BASE)
        L.start(1, "darwin", rec, snap)  # no after_install: the first install didn't succeed
        L.finish(1, "darwin", rec, lambda *a: found.append(a), True, snap)
        self.assertEqual(found, [])
        self.assertNotIn("left", rec["leftovers"])
        self.assertEqual(L.SNAPS, {})

    def test_coexist_mode_is_skipped(self):
        rec = {"slug": "onedrive/windows", "coexist_per_user": True}
        L.start(1, "windows", rec, snaps(BASE))
        self.assertNotIn("leftovers", rec)

    def test_retry_reports_the_first_runs_leftovers(self):
        # first run leaves a service; the retry's snapshot 0 already has it, so it isn't "created" again
        svc = "service:FooUpdate"
        prog = "dir:C:\\Program Files\\Foo"
        _, f1 = run("windows", ["service:Spooler"], ["service:Spooler", svc, prog], ["service:Spooler", svc],
                    slug="foo/windows")
        self.assertEqual(len(f1), 1)
        L.carry({"slug": "foo/windows"}, 1)
        _, f2 = run("windows", ["service:Spooler", svc], ["service:Spooler", svc, prog], ["service:Spooler", svc],
                    slug="foo/windows")
        self.assertEqual(len(f2), 1)
        self.assertIn(svc, f2[0][1])

    def test_os_churn_is_ignored(self):
        churn = ["task:\\Microsoft\\Windows\\EnterpriseMgmt\\SessionRetry\\X", "service:CDPUserSvc_6f65b"]
        task = "task:\\FooUpdateTask"
        rec, found = run("windows", ["service:Spooler"], ["service:Spooler", task] + churn,
                         ["service:Spooler", task] + churn, slug="foo/windows")
        self.assertEqual(rec["leftovers"]["items"], {"task": [task]})
        self.assertEqual(len(found), 1)

    def test_carry_only_counts_items_still_there(self):
        L.CARRY["foo/windows@1"] = ["service:Gone"]
        _, found = run("windows", ["service:Spooler"], ["service:Spooler"], ["service:Spooler"], slug="foo/windows")
        self.assertEqual(found, [])


class Recheck(unittest.TestCase):
    """The delayed recheck: a finding-kind leftover is saved, and only one still there later becomes a finding."""
    D = "/Library/LaunchDaemons/com.google.GoogleUpdater.wake.system.plist"
    U = "/Users/jane/Library/LaunchAgents/com.foo.agent.plist"

    def setUp(self):
        L.SNAPS.clear(); L.CARRY.clear(); L.RAW.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self._ws, L.R.WS = L.R.WS, self.tmp.name
        self._rm, L.RECHECK_MINUTES = L.RECHECK_MINUTES, 30
        self.pool = os.environ.pop("FMA_SOAK_POOL_SLOT", None)

    def tearDown(self):
        L.R.WS, L.RECHECK_MINUTES = self._ws, self._rm
        if self.pool is not None:
            os.environ["FMA_SOAK_POOL_SLOT"] = self.pool
        self.tmp.cleanup()

    def cycle(self, left, rec_extra=None, slug="google-chrome/darwin", host=865):
        """A cycle that leaves `left`, written as runner.finish would; returns (record, findings)."""
        rec = {"slug": slug, "host": host, "started": "2026-11-28T11:44:42", "findings": [], **(rec_extra or {})}
        snap = snaps(BASE, BASE + ["/Applications/Google Chrome.app"] + left, BASE + left)
        L.start(host, "darwin", rec, snap)
        L.after_install(host, "darwin", rec, snap)
        L.finish(host, "darwin", rec, lambda shape, msg: rec["findings"].append({"shape": shape, "msg": msg}), True, snap)
        rec["outcome"] = "findings" if rec["findings"] else "pass"
        p = L.R.record_path(rec)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        rec["record"] = p
        json.dump(rec, open(p, "w"))
        return rec

    def saved(self, host=865):
        return L.load_pending(host)

    def test_leftover_waits_for_the_recheck(self):
        rec = self.cycle([self.D])
        self.assertEqual(rec["findings"], [])
        self.assertEqual(rec["outcome"], "pass")
        self.assertIn("recheck", rec["leftovers"])
        e = self.saved()["google-chrome/darwin"]
        self.assertEqual(e["items"], [self.D])
        self.assertEqual(e["record"], os.path.join("results", "soak", "2026-11-28", "google-chrome_darwin-865-114442.json"))

    def test_not_due_yet_is_left_alone(self):
        self.cycle([self.D])
        calls = []
        L.recheck(865, snap=lambda h, p: calls.append(1) or set(BASE), present=lambda h, s: False)
        self.assertEqual(calls, [])  # no live query before it's due
        self.assertIn("google-chrome/darwin", self.saved())

    def test_cleared_later_is_not_a_finding(self):
        # 2026-11-28 on 865: GoogleUpdater removed its own wake daemon within the hour
        rec = self.cycle([self.D])
        L.recheck(865, snap=lambda h, p: set(BASE), present=lambda h, s: False, now=time_after(31))
        r = json.load(open(rec["record"]))
        self.assertEqual(r["outcome"], "pass")
        self.assertEqual(r["findings"], [])
        self.assertTrue(r["leftovers"]["recheck"]["result"].startswith("cleared"))
        self.assertEqual(self.saved(), {})
        self.assertFalse(os.path.exists(L.pending_path(865)))

    def test_still_there_becomes_a_finding_on_the_original_record(self):
        rec = self.cycle([self.D])
        L.recheck(865, snap=lambda h, p: set(BASE + [self.D]), present=lambda h, s: False, now=time_after(31))
        r = json.load(open(rec["record"]))
        self.assertEqual(r["outcome"], "findings")
        self.assertEqual(len(r["findings"]), 1)
        f = r["findings"][0]
        self.assertEqual(f["shape"], "leftover")
        self.assertTrue(f["msg"].startswith("the uninstall left 1 item the install created, still there"))  # rc_report match
        self.assertIn(self.D, f["msg"])
        self.assertEqual(self.saved(), {})

    def test_flaky_record_becomes_findings_others_keep_their_outcome(self):
        rec = self.cycle([self.D])
        r = json.load(open(rec["record"])); r["outcome"] = "flaky: findings on the first run, clean on the retry"
        json.dump(r, open(rec["record"], "w"))
        L.recheck(865, snap=lambda h, p: set(BASE + [self.D]), present=lambda h, s: False, now=time_after(31))
        self.assertEqual(json.load(open(rec["record"]))["outcome"], "findings")
        rec = self.cycle([self.D], slug="zoom/darwin")
        r = json.load(open(rec["record"])); r["outcome"] = "environment (known)"
        json.dump(r, open(rec["record"], "w"))
        L.recheck(865, snap=lambda h, p: set(BASE + [self.D]), present=lambda h, s: False, now=time_after(31))
        r = json.load(open(rec["record"]))
        self.assertEqual(r["outcome"], "environment (known)")
        self.assertEqual(len(r["findings"]), 1)

    def test_user_folder_items_are_saved_without_the_account_name(self):
        self.cycle([self.U])
        raw = open(L.pending_path(865)).read()
        self.assertNotIn("jane", raw)
        self.assertIn("/Users/<user>/Library/LaunchAgents/com.foo.agent.plist", raw)

    def test_user_folder_item_still_there_matches(self):
        rec = self.cycle([self.U])
        L.recheck(865, snap=lambda h, p: set(BASE + [self.U]), present=lambda h, s: False, now=time_after(31))
        r = json.load(open(rec["record"]))
        self.assertEqual(r["outcome"], "findings")
        self.assertNotIn("jane", json.dumps(r["findings"]))

    def test_no_answer_keeps_it_then_drops_it(self):
        rec = self.cycle([self.D])
        L.recheck(865, snap=lambda h, p: None, present=lambda h, s: False, now=time_after(31))
        self.assertIn("google-chrome/darwin", self.saved())
        L.recheck(865, snap=lambda h, p: None, present=lambda h, s: False, now=time_after(25 * 60))
        self.assertEqual(self.saved(), {})
        r = json.load(open(rec["record"]))
        self.assertEqual(r["outcome"], "pass")
        self.assertTrue(r["leftovers"]["recheck"]["result"].startswith("dropped"))

    def test_app_back_on_the_host_is_inconclusive(self):
        rec = self.cycle([self.D])
        L.recheck(865, snap=lambda h, p: set(BASE + [self.D]), present=lambda h, s: True, now=time_after(31))
        r = json.load(open(rec["record"]))
        self.assertEqual(r["outcome"], "pass")
        self.assertTrue(r["leftovers"]["recheck"]["result"].startswith("inconclusive"))

    def test_the_apps_own_next_cycle_rechecks_early(self):
        rec = self.cycle([self.D])
        L.recheck(865, "google-chrome/darwin", snap=lambda h, p: set(BASE + [self.D]), present=lambda h, s: False,
                  now=time_after(5))
        self.assertEqual(json.load(open(rec["record"]))["outcome"], "findings")
        self.assertEqual(self.saved(), {})

    def test_pool_runner_reports_right_away(self):
        rec = self.cycle([self.D], rec_extra={"pool_slot": 3})
        self.assertEqual(len(rec["findings"]), 1)
        self.assertEqual(self.saved(), {})

    def test_retry_record_takes_over_the_pending_recheck(self):
        first = self.cycle([self.D])
        second = {"slug": first["slug"], "host": 865, "record": first["record"].replace("114442", "115219")}
        L.retried(first, second)
        self.assertEqual(self.saved()["google-chrome/darwin"]["record"],
                         os.path.join("results", "soak", "2026-11-28", "google-chrome_darwin-865-115219.json"))

    def test_data_only_leftovers_are_never_saved(self):
        self.cycle(["/Library/Application Support/Google/GoogleUpdater"])
        self.assertEqual(self.saved(), {})


def time_after(minutes):
    """now for recheck(): `minutes` after the cycle's leftovers were saved."""
    return max(e["left_at"] for d in [L.load_pending(865)] for e in d.values()) + minutes * 60 if L.load_pending(865) \
        else None


class Kind(unittest.TestCase):
    def test_mac(self):
        k = lambda i: L.kind("darwin", i)
        self.assertEqual(k("/Applications/Foo.app"), "app")
        self.assertEqual(k("/Users/jane/Applications/Foo.app"), "app")
        self.assertEqual(k("/Users/jane/Library/LaunchAgents/com.foo.plist"), "launchd")
        self.assertEqual(k("/Library/PrivilegedHelperTools/com.foo.helper"), "helper")
        self.assertEqual(k("sysext:com.foo.network"), "extension")
        self.assertEqual(k("receipt:com.foo.pkg"), "receipt")
        self.assertEqual(k("/Users/jane/Library/Caches/com.foo"), "data")

    def test_windows(self):
        k = lambda i: L.kind("windows", i)
        self.assertEqual(k("dir:C:\\Program Files (x86)\\Foo"), "program_dir")
        self.assertEqual(k("dir:C:\\Users\\jane\\AppData\\Local\\Programs\\Foo"), "program_dir")
        self.assertEqual(k("dir:C:\\Users\\jane\\AppData\\Roaming\\Foo"), "data")
        self.assertEqual(k("dir:C:\\ProgramData\\Foo"), "data")
        self.assertEqual(k("key:HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Foo"),
                         "uninstall_key")
        self.assertEqual(k("task:\\FooUpdateTask"), "task")
        self.assertEqual(k("run:HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Run\\Foo"), "run_key")


class Query(unittest.TestCase):
    def test_no_script_text_the_firewall_blocks(self):
        # qa.fleetdm.com's WAF 403s on ${env:...(x86)}; the queries never carry PowerShell or shell syntax
        for q in L.QUERY.values():
            self.assertNotIn("${", q)
            self.assertNotIn("$env", q)


if __name__ == "__main__":
    unittest.main()
