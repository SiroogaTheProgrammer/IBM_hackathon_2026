"""Security tests for the local demo server (demo/server.py)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import threading
import unittest
from http.server import ThreadingHTTPServer

from behavioral_biometrics_nn.modules.base import ModuleResult, RiskModule
from behavioral_biometrics_nn.modules.composite import CompositeRiskEngine
from demo import server

JSON_HEADERS = {"Content-Type": "application/json"}
KEYS = [{"correction": False, "dwell": 80.0, "flight": 90.0}]


class _FixedModule(RiskModule):
    plugin_id = "fixed"

    def __init__(self, risk: float = 0.1):
        self.risk = risk

    def update(self, telemetry: dict) -> ModuleResult:
        return ModuleResult(self.plugin_id, self.risk, 1.0, "active")


class _BrokenModule(RiskModule):
    plugin_id = "broken"

    def update(self, telemetry: dict) -> ModuleResult:
        raise RuntimeError("/secret/path")


class DemoServerTests(unittest.TestCase):
    def setUp(self):
        self.module = _FixedModule()
        self.engine = CompositeRiskEngine([self.module], threshold=0.8, cycles=3)
        server._engine = self.engine
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.DemoHandler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, args=(0.01,), daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server._engine = None

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response, response.read()
        finally:
            connection.close()

    def tick(self, payload, **headers):
        body = payload if isinstance(payload, str) else json.dumps(payload)
        response, raw = self.request("POST", "/api/tick", body, {**JSON_HEADERS, **headers})
        return response.status, json.loads(raw)

    def escalate(self):
        self.module.risk = 1.0
        for _ in range(3):
            self.tick({"keys": KEYS})
        self.assertTrue(self.engine.escalated)

    def test_same_origin_tick_is_scored(self):
        status, body = self.tick({"keys": KEYS}, Origin=f"http://127.0.0.1:{self.port}")
        self.assertEqual(status, 200)
        self.assertEqual(body["verdict"], "ALLOW")

    def test_rebound_host_is_refused(self):
        for path in ("/", "/api/config"):
            response, _ = self.request("GET", path, headers={"Host": "evil.example"})
            self.assertEqual(response.status, 403)
        status, _ = self.tick({"keys": KEYS}, Host="127.0.0.1.evil.example")
        self.assertEqual(status, 403)

    def test_other_sites_cannot_reset_an_escalated_session(self):
        self.escalate()
        for headers, expected in (
            ({**JSON_HEADERS, "Origin": "https://evil.example"}, 403),
            ({**JSON_HEADERS, "Origin": "null"}, 403),
            ({"Content-Type": "text/plain"}, 415),
            ({}, 415),
        ):
            response, _ = self.request("POST", "/api/reset", "{}", headers)
            self.assertEqual(response.status, expected)
        self.assertTrue(self.engine.escalated)

    def test_idle_tick_does_not_hide_an_escalation(self):
        self.escalate()
        status, body = self.tick({"events": []})
        self.assertEqual(status, 200)
        self.assertTrue(body["idle"])
        self.assertTrue(body["escalated"])
        self.assertEqual(body["verdict"], "ESCALATE")

    def test_malformed_telemetry_is_rejected(self):
        for payload in (
            "[]",
            '"text"',
            '{"events": 5}',
            '{"events": [1]}',
            '{"events": [{"t": NaN, "x": 1, "y": 1}]}',
            '{"events": [{"t": 1e999, "x": 1, "y": 1}]}',
            '{"events": [{"t": "nan", "x": 1, "y": 1}]}',
            '{"nav": [{"tab": "home", "dwell": "x"}]}',
            json.dumps({"nav": [{"tab": "a" * 65, "dwell": 1}]}),
            json.dumps({"keys": KEYS * 501}),
            '{"keys": [{"dwell": true}]}',
            '{"device": {"blur_count": "x"}}',
            "[" * 200_000,
        ):
            with self.subTest(payload=payload[:50]):
                status, body = self.tick(payload)
                self.assertEqual(status, 400)
                self.assertIn("error", body)

    def test_oversized_body_is_refused(self):
        response, _ = self.request(
            "POST", "/api/tick", None,
            {**JSON_HEADERS, "Content-Length": str(server.MAX_BODY_BYTES + 1)},
        )
        self.assertEqual(response.status, 413)

    def test_page_policy_allows_only_its_own_script(self):
        response, page = self.request("GET", "/")
        policy = response.getheader("Content-Security-Policy")
        scripts = re.findall(rb"<script[^>]*>(.*?)</script>", page, re.DOTALL)
        self.assertEqual(len(scripts), 1)
        digest = base64.b64encode(hashlib.sha256(scripts[0]).digest()).decode()
        self.assertIn(f"script-src 'sha256-{digest}';", policy)
        self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
        self.assertNotIn("Python", response.getheader("Server"))

    def test_page_never_sends_which_key_was_pressed(self):
        page = server.INDEX_FILE.read_text(encoding="utf-8")
        self.assertNotRegex(page, r"key:\s*e\.(key|code)")


class EngineFailClosedTests(unittest.TestCase):
    def test_nan_risk_counts_as_maximal(self):
        result = ModuleResult("m", float("nan"), float("nan"), "active")
        self.assertEqual((result.risk_score, result.confidence), (1.0, 0.0))

    def test_module_errors_are_not_leaked(self):
        engine = CompositeRiskEngine([_BrokenModule()])
        with self.assertLogs("behavioral_biometrics_nn.modules.composite", "ERROR"):
            result = engine.update({})
        self.assertNotIn("/secret/path", json.dumps(result.to_dict()))


if __name__ == "__main__":
    unittest.main()
