"""prhost.py: the PR host cycle's guards and not-run paths, with the instance and downloads faked.
Run: python3 -m unittest discover -s tests"""
import json, os, sys, tempfile, unittest
from unittest import mock

os.environ.setdefault("FMA_SOAK_TOKEN", "test")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "soak"))
import prhost as H  # noqa: E402
import runner as R  # noqa: E402

ITEM = {"pr": 7, "head": "c" * 40, "slug": "foo/windows", "path": "ee/maintained-apps/outputs/foo/windows.json"}


def man(url="https://x/foo.msi", sha="no_check"):
    return {"versions": [{"version": "1", "installer_url": url, "sha256": sha, "install_script_ref": "i",
                          "uninstall_script_ref": "u", "queries": {"exists": "SELECT 1;"}}], "refs": {"i": "a", "u": "b"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        for obj, name, val in ((H, "HOST_DIR", os.path.join(self.tmp, "host")), (H, "PR_WS", os.path.join(self.tmp, "ws")),
                               (R, "WS", R.WS), (R, "FID", 99)):
            p = mock.patch.object(obj, name, val); p.start(); self.addCleanup(p.stop)
        self.calls = []
        p = mock.patch.object(R, "api", lambda *a, **k: self.calls.append(a) or (200, {})); p.start(); self.addCleanup(p.stop)


class Guards(Base):
    def test_soak_fleet_refused(self):
        with mock.patch.object(R, "FID", 65), self.assertRaises(SystemExit):
            H.guard()

    def test_isolate_moves_records_and_state(self):
        H.isolate()
        self.assertEqual(R.WS, H.PR_WS)
        self.assertTrue(R.record_path({"started": "2026-11-29T10:00:00", "slug": "a/darwin", "host": 1}).startswith(H.PR_WS))

    def test_installer_type(self):
        self.assertEqual(H.installer_type("https://x/a.MSI?sig=1"), "msi")
        self.assertEqual(H.installer_type("https://x/a.msix"), "msix")
        self.assertIsNone(H.installer_type("https://x/download"))


class Windows(Base):
    def run_one(self, manifest, **patches):
        with mock.patch.object(H.P, "fetch", lambda sha, path: manifest), \
                mock.patch.object(R, "run", side_effect=AssertionError("cycled")):
            ctx = [mock.patch.object(H, k, v) for k, v in patches.items()]
            for c in ctx: c.start()
            try:
                H.windows({"windows": [ITEM]}, 629)
            finally:
                for c in ctx: c.stop()
        return json.load(open(H.result_path(ITEM)))

    def test_msix_not_run(self):
        r = self.run_one(man(url="https://x/foo.msix"))
        self.assertTrue(r["outcome"].startswith("not run: msix installer"))

    def test_add_failed_not_run(self):
        r = self.run_one(man(), add_package=lambda *a: (None, "Fleet couldn't add it: received response status code 403"))
        self.assertEqual(r["outcome"], "not run: Fleet couldn't add it: received response status code 403")

    def test_add_gets_manifest_url_hash_and_scripts(self):
        seen = []
        self.run_one(man(sha="ab" * 32), add_package=lambda *a: seen.append(a) or (None, "stop"))
        self.assertEqual(seen, [("https://x/foo.msi", "ab" * 32, "a", "b")])

    def test_cycle_runs_with_override_and_title_is_removed(self):
        seen = {}
        def fake_run(fn, slug, host):
            seen["tid"] = R.TITLE_OVERRIDE.get(slug)
            seen["manifest"] = R.catalog_manifest(slug)
            return {"outcome": "pass", "findings": [], "record": os.path.join(H.PR_WS, "results", "soak", "x.json")}
        with mock.patch.object(H.P, "fetch", lambda sha, path: man()), mock.patch.object(R, "run", fake_run), \
                mock.patch.object(H, "add_package", lambda *a: (4242, None)):
            H.windows({"windows": [ITEM]}, 629)
        self.assertEqual(seen["tid"], 4242)
        self.assertEqual(seen["manifest"]["versions"][0]["installer_url"], "https://x/foo.msi")
        self.assertNotIn("foo/windows", R.TITLE_OVERRIDE)
        self.assertIn(("DELETE", "/software/titles/4242/available_for_install?fleet_id=99"), self.calls)
        self.assertEqual(json.load(open(H.result_path(ITEM)))["outcome"], "pass")


class AddPackage(Base):
    """Fleet fetches the installer from the URL (POST /software/batch); the runner never uploads it."""
    def add(self, replies, sha="ab" * 32, timeout=1800):
        replies = iter(replies)
        def api(*a):
            self.calls.append(a)
            return next(replies)
        with mock.patch.object(R, "api", api), mock.patch.object(H.time, "sleep"):
            return H.add_package("https://x/foo.msi", sha, "inst", "uninst", timeout=timeout)

    FLEET = (200, {"fleet": {"name": "fma-soak PR checks"}})

    def test_posts_url_hash_and_scripts_then_polls_for_the_title(self):
        r = self.add([self.FLEET, (202, {"request_uuid": "u1"}), (200, {"status": "processing"}),
                      (200, {"status": "completed", "packages": [{"title_id": 77, "url": "https://x/foo.msi"}]})])
        self.assertEqual(r, (77, None))
        method, path, body = self.calls[1]
        self.assertEqual((method, path), ("POST", "/software/batch?fleet_name=fma-soak+PR+checks"))
        self.assertEqual(body, {"software": [{"url": "https://x/foo.msi", "sha256": "ab" * 32,
                                              "install_script": "inst", "uninstall_script": "uninst"}]})
        self.assertEqual(self.calls[2][:2], ("GET", "/software/batch/u1?fleet_name=fma-soak+PR+checks"))

    def test_no_check_hash_is_left_out(self):
        self.add([self.FLEET, (202, {"request_uuid": "u1"}), (200, {"status": "completed", "packages": [{"title_id": 5}]})],
                 sha="no_check")
        self.assertNotIn("sha256", self.calls[1][2]["software"][0])

    def test_failed_add_returns_fleets_reason(self):
        r = self.add([self.FLEET, (202, {"request_uuid": "u1"}),
                      (200, {"status": "failed", "message": "URL (https://x/foo.msi) received response status code 403"})])
        self.assertEqual(r, (None, "Fleet couldn't add it: URL (https://x/foo.msi) received response status code 403"))

    def test_hash_mismatch_removes_the_title(self):
        r = self.add([self.FLEET, (202, {"request_uuid": "u1"}),
                      (200, {"status": "completed", "packages": [{"title_id": 77, "hash_sha256": "cd" * 32}]}), (204, {})])
        self.assertEqual(r, (None, "SHA-256 mismatch (see the installer row)"))
        self.assertEqual(self.calls[-1], ("DELETE", "/software/titles/77/available_for_install?fleet_id=99"))

    def test_refused_add_is_not_polled(self):
        r = self.add([self.FLEET, (422, {"message": "Validation Failed: install script required"})])
        self.assertEqual(r, (None, "add refused 422: Validation Failed: install script required"))
        self.assertEqual(len(self.calls), 2)

    def test_gives_up_after_the_timeout(self):
        clock = iter(range(0, 10_000, 60))
        with mock.patch.object(H.time, "time", lambda: next(clock)):
            r = self.add([self.FLEET, (202, {"request_uuid": "u1"})] + [(200, {"status": "processing"})] * 50, timeout=600)
        self.assertEqual(r, (None, "Fleet was still adding it after 10 min"))

    def test_unknown_fleet_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "fleet's name"):
            self.add([(404, {"message": "Resource Not Found"})])


class Publish(unittest.TestCase):
    def test_origin_gets_manifest_and_apps_entry(self):
        d = tempfile.mkdtemp()
        item = dict(ITEM, slug="foo/darwin")
        cat = H.publish(d, item, man(), {"slug": "foo/darwin", "name": "Foo"})
        self.assertTrue(os.path.exists(os.path.join(cat, "foo", "darwin.json")))
        H.publish(d, item, man(), {"slug": "foo/darwin", "name": "Foo 2"})
        apps = json.load(open(os.path.join(cat, "apps.json")))["apps"]
        self.assertEqual([a["name"] for a in apps], ["Foo 2"])


if __name__ == "__main__":
    unittest.main()
