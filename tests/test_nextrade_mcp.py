"""Read-only NexTrade MCP server: allowlist, local-only, GET-only, port discovery, truncation."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from mcp_server import nextrade_readonly as srv


class _FakeDashboard(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).calls.append(("GET", self.path))
        body = {"ok": True, "path": self.path}
        if self.path.startswith("/api/journal"):
            body = {"rows": ["x" * 100] * 2000}  # big payload
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):  # must never be used
        type(self).calls.append(("POST", self.path))
        self.send_response(405)
        self.end_headers()


class TestNexTradeReadonlyMcp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = HTTPServer(("127.0.0.1", 0), _FakeDashboard)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def setUp(self):
        _FakeDashboard.calls.clear()
        srv._base_url = None
        self.env = mock.patch.dict("os.environ", {"NEXTRADE_URL": f"http://127.0.0.1:{self.port}"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        srv._base_url = None

    def test_tools_only_get_allowlisted_paths(self):
        out = json.loads(srv.paper_positions())
        self.assertEqual(out["path"], "/api/positions")
        json.loads(srv.live_price("reliance"))
        self.assertTrue(all(m == "GET" for m, _ in _FakeDashboard.calls))
        self.assertIn(("GET", "/api/ltp?symbol=RELIANCE&exchange=NSE"), _FakeDashboard.calls)

    def test_side_effect_endpoints_are_refused(self):
        for path in ("/api/opportunities/rescan", "/api/external_scan/run", "/api/download_excel",
                     "/api/execute_paper_trade"):
            with self.assertRaises(ValueError):
                srv._get_raw(f"http://127.0.0.1:{self.port}", path)
        self.assertEqual(_FakeDashboard.calls, [])

    def test_bad_symbol_rejected_without_a_request(self):
        out = json.loads(srv.live_price("RELIANCE; DROP"))
        self.assertIn("error", out)
        self.assertFalse(any("/api/ltp" in p for _, p in _FakeDashboard.calls))

    def test_non_local_url_refused(self):
        with mock.patch.dict("os.environ", {"NEXTRADE_URL": "http://example.com:8580"}):
            srv._base_url = None
            with self.assertRaises(ValueError):
                srv._find_dashboard()

    def test_large_payload_truncated(self):
        text = srv.trade_journal()
        self.assertLessEqual(len(text), srv.MAX_CHARS + 80)
        self.assertIn("[truncated:", text)

    def test_dashboard_down_returns_error_not_exception(self):
        with mock.patch.dict("os.environ", {"NEXTRADE_URL": "http://127.0.0.1:9"}):
            srv._base_url = None
            out = json.loads(srv.system_status())
        self.assertIn("not running", out["error"])

    def test_no_tool_can_change_anything(self):
        tools = asyncio.run(srv.mcp.list_tools())
        names = {t.name for t in tools}
        self.assertEqual(len(names), 13)
        bad = re.compile(r"place|order_create|execute|arm|cancel|close|modify|delete|rescan|square", re.I)
        self.assertEqual([n for n in names if bad.search(n) and n != "scheduled_paper_orders"], [])


if __name__ == "__main__":
    unittest.main()
