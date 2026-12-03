"""runner.named_after_uninstall / programs_named: an Add or Remove Programs entry with the app's own name that the
exists query misses (Omnissa Horizon Client's publisher-less Burn bundle key, #60688). Run: python3 -m unittest discover tests"""
import os, sys, unittest
from unittest import mock

os.environ.setdefault("FMA_SOAK_TOKEN", "test")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "soak"))
import runner  # noqa: E402

# what 861 answered on 2026-12-03 after two passing cycles
BUNDLE = {"name": "Omnissa Horizon Client", "version": "8.20.1.43782309723", "publisher": "",
          "identifying_number": "{dbea5e2e-02e3-47e1-bcf1-4264c33dd036}"}


class NamedAfterUninstall(unittest.TestCase):
    def run_check(self, answers, name="Omnissa Horizon Client"):
        sent, findings, rec = [], [], {}
        answers = iter(answers)

        def api(method, path, body=None, **kw):
            sent.append(body["query"])
            return next(answers)
        with mock.patch.object(runner, "api", api), mock.patch.object(runner.time, "sleep"):
            runner.named_after_uninstall(861, name, rec, lambda shape, msg: findings.append((shape, msg)))
        return findings, rec, sent

    def test_publisher_less_bundle_key_is_a_leftover(self):
        findings, rec, sent = self.run_check([(200, {"rows": [BUNDLE]}), (200, {"rows": [BUNDLE]})])
        self.assertEqual(len(findings), 1)
        shape, msg = findings[0]
        self.assertEqual(shape, "leftover")
        self.assertIn("'Omnissa Horizon Client'", msg)
        self.assertIn("8.20.1.43782309723, publisher none, {dbea5e2e-02e3-47e1-bcf1-4264c33dd036}", msg)
        self.assertEqual(rec["programs_named_after_uninstall"], [BUNDLE])
        self.assertIn("WHERE name = 'Omnissa Horizon Client'", sent[0])
        self.assertNotIn("publisher =", sent[0])

    def test_entry_gone_after_the_wait_is_not_a_finding(self):
        findings, rec, _ = self.run_check([(200, {"rows": [BUNDLE]}), (200, {"rows": []})])
        self.assertEqual(findings, [])
        self.assertEqual(rec["programs_named_after_uninstall"], [])

    def test_no_entry_no_finding_and_one_query(self):
        findings, rec, sent = self.run_check([(200, {"rows": []})])
        self.assertEqual((findings, len(sent)), ([], 1))

    def test_host_that_never_answers_is_not_a_finding(self):
        findings, rec, _ = self.run_check([(0, {"error": "timeout"})] * 3)
        self.assertEqual(findings, [])
        self.assertIsNone(rec["programs_named_after_uninstall"])

    def test_quote_in_the_name_is_escaped(self):
        _, _, sent = self.run_check([(200, {"rows": []})], name="O'Reilly Reader")
        self.assertIn("name = 'O''Reilly Reader'", sent[0])

    def test_no_name_skips_the_check(self):
        findings, rec, sent = self.run_check([], name=None)
        self.assertEqual((findings, sent, rec), ([], [], {}))


if __name__ == "__main__":
    unittest.main()
