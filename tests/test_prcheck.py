"""prcheck.py: manifest diff, static checks, installer row, verdict and draft, with GitHub and downloads faked.
Run: python3 -m unittest discover -s tests"""
import hashlib, io, os, sys, unittest, urllib.error
from unittest import mock

os.environ.setdefault("FMA_SOAK_TOKEN", "test")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "soak"))
import prcheck as P  # noqa: E402


def man(version="1.0", url="https://x/foo-1.0.dmg", sha="a" * 64, install="echo i", uninstall="echo u",
        exists="SELECT 1 FROM apps WHERE bundle_identifier = 'com.foo';", patched="SELECT 1 WHERE 1;"):
    return {"versions": [{"version": version, "installer_url": url, "sha256": sha, "install_script_ref": "i1",
                          "uninstall_script_ref": "u1", "queries": {"exists": exists, "patched": patched},
                          "default_categories": ["Productivity"]}],
            "refs": {"i1": install, "u1": uninstall}}


def ok_dl(url, want, unpinned_ok=False):
    return P.row("installer", True, "fake")


class Changes(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(P.changes(None, man()), ["new app"])
        self.assertEqual(P.changes(man(), None), ["removed"])
        c = P.changes(man(), man(version="1.1", url="https://x/foo-1.1.dmg", sha="b" * 64))
        self.assertEqual(c, ["version 1.0 → 1.1", "installer URL", "SHA-256"])
        self.assertEqual(P.changes(man(), man(uninstall="rm -rf x")), ["uninstall script"])
        self.assertEqual(P.changes(man(), man(exists="SELECT 2;")), ["exists query"])
        self.assertEqual(P.changes(man(), man()), ["no change to the current version"])


class Static(unittest.TestCase):
    def test_good(self):
        self.assertEqual(P.verdict(P.static(man(), man(version="1.1"))), "pass")

    def test_unresolved_ref_fails(self):
        m = man(); m["refs"].pop("u1")
        r = {x["check"]: x for x in P.static(None, m)}
        self.assertFalse(r["refs"]["ok"])
        self.assertIn("uninstall_script_ref", r["refs"]["detail"])

    def test_empty_script_fails(self):
        self.assertFalse({x["check"]: x for x in P.static(None, man(install="  "))}["refs"]["ok"])

    def test_query_not_select_fails(self):
        r = {x["check"]: x for x in P.static(None, man(patched=""))}
        self.assertFalse(r["queries"]["ok"])

    def test_version_backwards_is_a_warning(self):
        r = {x["check"]: x for x in P.static(man(version="2.0"), man(version="1.9"))}
        self.assertEqual(r["version"]["ok"], "warn")
        self.assertEqual(P.verdict(list(r.values())), "warn")


class Download(unittest.TestCase):
    def fake(self, body=b"installer", status=None, length=None):
        class Resp(io.BytesIO):
            headers = {"Content-Length": str(length)} if length else {}
            def __enter__(s): return s
            def __exit__(s, *a): return False
        if status:
            return mock.patch.object(P.urllib.request, "urlopen",
                                     side_effect=urllib.error.HTTPError("u", status, "x", {}, None))
        return mock.patch.object(P.urllib.request, "urlopen", return_value=Resp(body))

    def test_match(self):
        with self.fake(b"abc"):
            self.assertTrue(P.download("https://x/u", hashlib.sha256(b"abc").hexdigest())["ok"])

    def test_mismatch_fails(self):
        with self.fake(b"abc"):
            r = P.download("https://x/u", "0" * 64)
        self.assertFalse(r["ok"])
        self.assertIn("mismatch", r["detail"])

    def test_404_fails(self):
        with self.fake(status=404):
            self.assertIn("HTTP 404", P.download("https://x/u", "0" * 64)["detail"])

    def test_no_check_warns_only_when_the_pr_owns_it(self):
        with self.fake(b"abc"):
            self.assertEqual(P.download("https://x/u", "no_check")["ok"], "warn")
        with self.fake(b"abc"):
            self.assertIs(P.download("https://x/u", "no_check", unpinned_ok=True)["ok"], True)

    def test_too_big_is_not_run(self):
        with self.fake(b"abc", length=5 << 30):
            self.assertIsNone(P.download("https://x/u", "0" * 64, max_mb=100)["ok"])

    def test_query_only_pr_passes_its_no_check_app(self):
        # #59722: Chrome's exists/patched queries changed; Chrome's sha256 has always been no_check
        old, new = man(sha="no_check"), man(sha="no_check", exists="SELECT 1 FROM apps WHERE x;")
        seen = {}
        def dl(url, want, unpinned_ok=False):
            seen["unpinned_ok"] = unpinned_ok
            return P.row("installer", True, "")
        P.check_app("google-chrome/darwin", old, new, dl)
        self.assertTrue(seen["unpinned_ok"])
        P.check_app("google-chrome/darwin", None, new, dl)
        self.assertFalse(seen["unpinned_ok"])


class PR(unittest.TestCase):
    PR = {"number": 1, "title": "t", "url": "u", "author": "a", "association": "MEMBER", "draft": False,
          "head": "h" * 40, "base": "b" * 40,
          "files": [{"path": "ee/maintained-apps/outputs/foo/darwin.json", "status": "modified"},
                    {"path": "ee/maintained-apps/outputs/bar/windows.json", "status": "added"},
                    {"path": "ee/maintained-apps/outputs/old/darwin.json", "status": "removed"}]}

    def test_check_pr_reads_merge_base_and_head(self):
        got = []
        def get(sha, path):
            got.append((sha[:1], path.split("/")[-2]))
            return man(version="2.0") if sha.startswith("h") else man()
        apps = P.check_pr(self.PR, dl=ok_dl, get=get, base_of=lambda b, h: "m" * 40)
        self.assertEqual([a["slug"] for a in apps], ["bar/windows", "foo/darwin", "old/darwin"])
        self.assertEqual(sorted(got), [("h", "bar"), ("h", "foo"), ("m", "foo"), ("m", "old")])
        self.assertEqual([a["verdict"] for a in apps], ["pass", "pass", "removed"])
        self.assertEqual(P.pr_verdict(apps), "pass")

    def test_draft_says_it_is_a_draft_and_names_failures(self):
        apps = [P.check_app("foo/darwin", man(), man(version="2.0"),
                            lambda u, w, unpinned_ok=False: P.row("installer", False, "download failed: HTTP 404"))]
        d = P.draft(self.PR, apps)
        self.assertTrue(d.startswith("<!-- DRAFT, not posted."))
        self.assertIn("## FMA soak: #1 ❌ 1 of 1 app(s) fail", d)
        self.assertIn("- ❌ FAIL installer — download failed: HTTP 404", d)
        self.assertIn("⏭️ NOT RUN host cycle", d)


class Host(unittest.TestCase):
    """Phase 5 step 2: trust filter, host rows from prhost.py results, the plan, and refresh."""
    PR = dict(PR.PR)

    def setUp(self):
        import tempfile, json
        self.json = json
        self.tmp = tempfile.mkdtemp()
        for name, val in (("HOST_DIR", os.path.join(self.tmp, "host")), ("DRAFTS", os.path.join(self.tmp, "prs")),
                          ("STATE", os.path.join(self.tmp, "prs.json")), ("HOST_PLATFORMS", {"darwin", "windows"})):
            p = mock.patch.object(P, name, val); p.start(); self.addCleanup(p.stop)
        os.makedirs(P.HOST_DIR)

    def get(self, sha, path):
        return None if "new" in path and sha.startswith("m") else man(version="2.0" if sha.startswith("h") else "1.0")

    def apps(self, pr):
        return P.check_pr(pr, dl=ok_dl, get=self.get, base_of=lambda b, h: "m" * 40)

    def write(self, slug, **r):
        app, plat = slug.split("/")
        self.json.dump(r, open(os.path.join(P.HOST_DIR, f"1-{'h' * 10}-{app}_{plat}.json"), "w"))

    def host(self, apps, slug):
        return next(r for a in apps if a["slug"] == slug for r in a["rows"] if r["check"] == "host cycle")

    def test_outside_author_never_cycles(self):
        apps = self.apps(dict(self.PR, association="CONTRIBUTOR"))
        self.assertIn("isn't a fleetdm member", self.host(apps, "foo/darwin")["detail"])
        self.assertFalse(any(a["host_pending"] for a in apps))
        self.assertEqual(P.plan_items([(self.PR, apps)]), {"darwin": [], "windows": []})

    def test_member_pending_until_a_result_lands(self):
        apps = self.apps(self.PR)
        self.assertEqual(sorted(a["slug"] for a in apps if a["host_pending"]), ["bar/windows", "foo/darwin"])
        plan = P.plan_items([(self.PR, apps)])
        self.assertEqual([i["slug"] for i in plan["darwin"]], ["foo/darwin"])
        self.assertEqual(plan["windows"][0]["path"], "ee/maintained-apps/outputs/bar/windows.json")
        self.write("foo/darwin", outcome="pass", where="runner")
        self.write("bar/windows", outcome="findings (reproduced on retry)", findings=["[S3] x"], where="629")
        apps = self.apps(self.PR)
        self.assertTrue(self.host(apps, "foo/darwin")["ok"])
        self.assertIs(self.host(apps, "bar/windows")["ok"], False)
        self.assertFalse(any(a["host_pending"] for a in apps))
        self.assertEqual(P.pr_verdict(apps), "fail")

    def test_unfinished_run_retries_once(self):
        self.write("foo/darwin", outcome="running", attempt=1)
        self.assertTrue(next(a for a in self.apps(self.PR) if a["slug"] == "foo/darwin")["host_pending"])
        self.write("foo/darwin", outcome="running", attempt=2)
        a = next(a for a in self.apps(self.PR) if a["slug"] == "foo/darwin")
        self.assertFalse(a["host_pending"])
        self.assertIn("didn't finish", self.host([a], "foo/darwin")["detail"])

    def test_force_redoes_a_final_host_result(self):
        self.write("foo/darwin", outcome="findings (reproduced on retry)", findings=["[install] x"], attempt=1)
        self.assertFalse(next(a for a in self.apps(self.PR) if a["slug"] == "foo/darwin")["host_pending"])
        apps = P.check_pr(self.PR, dl=ok_dl, get=self.get, base_of=lambda b, h: "m" * 40, redo_host=True)
        self.assertTrue(next(a for a in apps if a["slug"] == "foo/darwin")["host_pending"])
        self.assertIsNone(P.host_result(self.PR, "foo/darwin"))  # attempt count starts over

    def test_force_one_app_only(self):
        self.write("foo/darwin", outcome="pass", attempt=1)
        self.write("bar/windows", outcome="pass", attempt=1)
        apps = P.check_pr(self.PR, dl=ok_dl, get=self.get, base_of=lambda b, h: "m" * 40, redo_host={"bar/windows"})
        self.assertEqual([a["slug"] for a in apps if a["host_pending"]], ["bar/windows"])
        self.assertIsNotNone(P.host_result(self.PR, "foo/darwin"))
        apps = self.apps(self.PR)
        for a in apps:
            a["host_pending"] = True
        plan = P.plan_items([(self.PR, apps)], {"foo/darwin"})
        self.assertEqual(([i["slug"] for i in plan["darwin"]], plan["windows"]), (["foo/darwin"], []))

    def test_platform_without_host_not_pending(self):
        with mock.patch.object(P, "HOST_PLATFORMS", {"darwin"}):
            apps = self.apps(self.PR)
        self.assertIn("no windows host", self.host(apps, "bar/windows")["detail"])
        self.assertFalse(next(a for a in apps if a["slug"] == "bar/windows")["host_pending"])

    def test_environment_and_flaky_warn(self):
        self.assertEqual(P.host_row({"outcome": "flaky: findings on the first run, clean on the retry"})["ok"], "warn")
        self.assertEqual(P.host_row({"outcome": "environment: host needs a restart"})["ok"], "warn")
        self.assertIsNone(P.host_row({"outcome": "not run: msix installer can't be a custom package"})["ok"])

    def test_plan_order_and_cap(self):
        pr = dict(self.PR, files=[{"path": f"ee/maintained-apps/outputs/a{i}/darwin.json", "status": "modified"}
                                  for i in range(4)] + [{"path": "ee/maintained-apps/outputs/new/darwin.json", "status": "added"}])
        with mock.patch.object(P, "PER_RUN", {"darwin": 2, "windows": 0}):
            plan = P.plan_items([(pr, self.apps(pr))])
        self.assertEqual([i["slug"] for i in plan["darwin"]], ["new/darwin", "a0/darwin"])

    def test_refresh_swaps_host_rows_without_downloading(self):
        apps = self.apps(self.PR)
        st = {"1": {"head": self.PR["head"], "verdict": "pass", "host_pending": ["bar/windows", "foo/darwin"],
                    "detail": {"pr": {"number": 1, "head": self.PR["head"], "association": "MEMBER"}, "apps": apps}}}
        self.json.dump(st, open(P.STATE, "w"))
        self.write("foo/darwin", outcome="pass", where="runner")
        os.makedirs(P.DRAFTS)
        with mock.patch.object(P.R, "build", lambda: "x"), mock.patch.object(P, "download", side_effect=AssertionError):
            P.refresh()
        st = self.json.load(open(P.STATE))
        self.assertEqual(st["1"]["host_pending"], ["bar/windows"])
        d = open(os.path.join(P.DRAFTS, "1.md")).read()
        self.assertIn("✅ PASS host cycle — install ×2", d)
        self.assertIn("pending: queued for the next host run", d)


if __name__ == "__main__":
    unittest.main()
