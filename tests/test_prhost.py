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

    def test_too_big_not_run(self):
        r = self.run_one(man(), download_to=lambda *a: (None, "installer is 300 MB; qa.fleetdm.com takes uploads up to ~95 MB"))
        self.assertIn("300 MB", r["outcome"])

    def test_upload_refused_not_run_and_cycle_uses_title(self):
        r = self.run_one(man(), download_to=lambda *a: (os.path.join(self.tmp, "f.msi"), None),
                         upload=lambda *a: (None, "upload refused 413: too large"))
        self.assertIn("413", r["outcome"])

    def test_cycle_runs_with_override_and_title_is_removed(self):
        seen = {}
        def fake_run(fn, slug, host):
            seen["tid"] = R.TITLE_OVERRIDE.get(slug)
            seen["manifest"] = R.catalog_manifest(slug)
            return {"outcome": "pass", "findings": [], "record": os.path.join(H.PR_WS, "results", "soak", "x.json")}
        with mock.patch.object(H.P, "fetch", lambda sha, path: man()), mock.patch.object(R, "run", fake_run), \
                mock.patch.object(H, "download_to", lambda *a: (os.path.join(self.tmp, "f.msi"), None)), \
                mock.patch.object(H, "upload", lambda *a: (4242, None)):
            H.windows({"windows": [ITEM]}, 629)
        self.assertEqual(seen["tid"], 4242)
        self.assertEqual(seen["manifest"]["versions"][0]["installer_url"], "https://x/foo.msi")
        self.assertNotIn("foo/windows", R.TITLE_OVERRIDE)
        self.assertIn(("DELETE", "/software/titles/4242/available_for_install?fleet_id=99"), self.calls)
        self.assertEqual(json.load(open(H.result_path(ITEM)))["outcome"], "pass")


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
