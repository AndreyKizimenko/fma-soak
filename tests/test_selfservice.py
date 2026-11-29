import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "soak"))
import runner


class Due(unittest.TestCase):
    def test_share_bounds(self):
        saved = runner.CFG.get("self_service")
        try:
            runner.CFG["self_service"] = {"share": 0}
            self.assertFalse(any(runner.self_service_due(f"a{i}/darwin", "2026-11-21") for i in range(50)))
            runner.CFG["self_service"] = {"share": 1}
            self.assertTrue(all(runner.self_service_due(f"a{i}/darwin", "2026-11-21") for i in range(50)))
            runner.CFG["self_service"] = {"share": 0.25}
            n = sum(runner.self_service_due(f"a{i}/darwin", "2026-11-21") for i in range(400))
            self.assertTrue(60 < n < 140, n)
            self.assertEqual(runner.self_service_due("x/darwin", "2026-11-21"), runner.self_service_due("x/darwin", "2026-11-21"))
        finally:
            runner.CFG["self_service"] = saved


class Request(unittest.TestCase):
    def test_token_stays_on_host_and_status_parsed(self):
        sent = {}
        saved = runner.run_script
        runner.run_script = lambda host, body, timeout=0: sent.update(body=body) or {"output": "SS_STATUS=202 "}
        try:
            self.assertEqual(runner.self_service_request(1, 42, "darwin"), (202, ""))
        finally:
            runner.run_script = saved
        self.assertIn("/opt/orbit/identifier", sent["body"])
        self.assertIn("/api/latest/fleet/device/$T/software/install/42", sent["body"])

    def _send(self, output, env=None):
        sent = {}
        saved, saved_env = runner.run_script, os.environ.get("FMA_SOAK_CA_FILE")
        runner.run_script = lambda host, body, timeout=0: sent.update(body=body) or {"output": output}
        try:
            if env is None:
                os.environ.pop("FMA_SOAK_CA_FILE", None)
            else:
                os.environ["FMA_SOAK_CA_FILE"] = env
            return runner.self_service_request(1, 42, "darwin"), sent["body"]
        finally:
            runner.run_script = saved
            if saved_env is None:
                os.environ.pop("FMA_SOAK_CA_FILE", None)
            else:
                os.environ["FMA_SOAK_CA_FILE"] = saved_env

    def test_ca_file_reaches_host_curl(self):
        _, body = self._send("SS_STATUS=202 ", "/tmp/x/cert.pem")
        self.assertIn("curl -s -m 60 --cacert '/tmp/x/cert.pem' -o", body)
        _, body = self._send("SS_STATUS=202 ")
        self.assertIn("curl -s -m 60 -o", body)
        self.assertNotIn("__CURL_CA__", body)

    def test_unreachable_is_named(self):
        (st, msg), _ = self._send("SS_STATUS=000 ")
        self.assertEqual(st, 0)
        self.assertIn("never reached Fleet", msg)


if __name__ == "__main__":
    unittest.main()
