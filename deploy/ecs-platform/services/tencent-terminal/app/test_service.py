"""HTTP-contract tests with a fake terminal backend; no SDK/cloud calls."""
import http.client
import json
import os
import threading
import unittest
from unittest.mock import patch

from provider import API, Error
from server import Server, scrub_routing_environment


class FakeTerminals:
    def __init__(self):
        self.lock = threading.RLock()
        self.sessions = {"uncertain": {"state": "unknown"}, "live": {"state": "running"}}
        self.calls = []

    def inventory(self, cursor):
        self.calls.append(("inventory", cursor))
        return {"sandboxes": [{"id": "existing-sid", "state": "running"}], "next_cursor": None}

    def open(self, sid, cols, rows):
        self.calls.append(("open", sid, cols, rows))
        return {"id": "tencent-session", "sandbox_id": sid, "state": "running", "cursor": 0}

    def read(self, tid, cursor):
        self.calls.append(("read", tid, cursor))
        return {"id": tid, "output": "test output", "cursor": cursor + 11, "closed": False}

    def write(self, tid, data):
        self.calls.append(("write", tid, data))
        return {"ok": True}

    def resize(self, tid, cols, rows):
        self.calls.append(("resize", tid, cols, rows))
        return {"ok": True}

    def close(self, tid):
        self.calls.append(("close", tid))
        return {"ok": True, "state": "closed"}


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.terminals = FakeTerminals()
        self.origin = "https://console.example:9527"
        self.token = "sidecar-private-" + "a" * 40
        self.server = Server(("127.0.0.1", 0), self.terminals, self.token, self.origin)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.auth = {"X-Aries-Proxy-Token": self.token}
        self.mutation = {**self.auth, "Origin": self.origin,
                         "Content-Type": "application/json", "X-Aries-Console": "1"}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, path, method="GET", body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=True).encode()
            connection.request(method, path, body=body, headers=headers if headers is not None else self.auth)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_every_surface_requires_private_proxy_auth(self):
        for path in ("/", "/app.js", "/style.css", "/api/health", "/api/sandboxes", "/api/terminals/id"):
            for headers in ({}, {"X-Aries-Proxy-Token": "bad"}, {"X-Aries-Proxy-Token": "\xe9"}):
                with self.subTest(path=path, headers=headers):
                    status, _, raw = self.request(path, headers=headers)
                    self.assertEqual(status, 401)
                    self.assertEqual(json.loads(raw)["error"], "authentication_required")
        self.assertEqual(self.terminals.calls, [])

    def test_other_vendor_token_cannot_access_tencent_service(self):
        for method, path, body in [("GET", "/api/sandboxes", None),
                                   ("POST", "/api/terminals", {"sandbox_id": "sid"}),
                                   ("DELETE", "/api/terminals/volc-session", {})]:
            headers = {**self.mutation, "X-Aries-Proxy-Token": "volc-private-" + "v" * 40}
            self.assertEqual(self.request(path, method, body, headers)[0], 401)
        self.assertEqual(self.terminals.calls, [])

    def test_sdk_and_proxy_environment_cannot_override_private_config(self):
        inherited = {"E2B_API_KEY": "OTHER_VENDOR_SECRET", "E2B_API_URL": "https://other.example",
                     "E2B_SANDBOX_URL": "https://other-sandbox.example", "E2B_DOMAIN": "other.example",
                     "E2B_ACCESS_TOKEN": "OTHER_VENDOR_TOKEN", "E2B_UNEXPECTED_ROUTING_FLAG": "1",
                     "HTTP_PROXY": "http://proxy.example", "https_proxy": "http://proxy.example",
                     "ALL_PROXY": "socks5://proxy.example", "LANG": "C.UTF-8"}
        with patch.dict(os.environ, inherited, clear=True):
            scrub_routing_environment()
            self.assertEqual(dict(os.environ), {"LANG": "C.UTF-8"})

    def test_health_is_readonly_reports_only_public_status(self):
        status, headers, raw = self.request("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"ok": True, "provider": "tencent", "endpoint": API, "recovery_pending": 1})
        self.assertNotIn(self.token.encode(), raw)
        self.assertEqual(self.terminals.calls, [])
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_mutations_require_same_origin_json_and_console_header(self):
        variants = [({k:v for k,v in self.mutation.items() if k != "Origin"}, 403),
                    ({**self.mutation, "Origin": "https://evil.example"}, 403),
                    ({**self.mutation, "Origin": "null"}, 403),
                    ({**self.mutation, "Sec-Fetch-Site": "cross-site"}, 403),
                    ({k:v for k,v in self.mutation.items() if k != "X-Aries-Console"}, 403),
                    ({**self.mutation, "Content-Type": "text/plain"}, 415)]
        for headers, expected in variants:
            with self.subTest(headers=headers):
                self.assertEqual(self.request("/api/terminals", "POST", {"sandbox_id": "sid"}, headers)[0], expected)
        self.assertEqual(self.terminals.calls, [])

    def test_request_body_format_and_size_limits(self):
        for body, headers, expected in [
            (b"invalid", self.mutation, 400), ([], self.mutation, 400),
            (b'{"cols":NaN}', self.mutation, 400),
            (b"{}", {**self.mutation, "Content-Length": "invalid"}, 400),
            (b"{}", {**self.mutation, "Content-Length": "-1"}, 413),
            (b"{}", {**self.mutation, "Content-Length": "131073"}, 413),
            (b"0\r\n\r\n", {**self.mutation, "Transfer-Encoding": "chunked"}, 400),
        ]:
            with self.subTest(body=body, expected=expected):
                self.assertEqual(self.request("/api/terminals", "POST", body, headers)[0], expected)
        self.assertEqual(self.terminals.calls, [])

    def test_create_terminal_types_and_forbidden_fields_checked_before_backend(self):
        invalid = [{}, {"sandbox_id": 7}, {"sandbox_id": "a/b"}, {"sandbox_id": "a" * 129},
                   {"sandbox_id": "sid", "cols": True}, {"sandbox_id": "sid", "cols": "100"},
                   {"sandbox_id": "sid", "cols": 19}, {"sandbox_id": "sid", "rows": 201},
                   {"sandbox_id": "sid", "api_url": "https://other"},
                   {"sandbox_id": "sid", "template_id": "template"}]
        for body in invalid:
            with self.subTest(body=body):
                self.assertEqual(self.request("/api/terminals", "POST", body, self.mutation)[0], 400)
        self.assertEqual(self.terminals.calls, [])
        status, _, raw = self.request("/api/terminals", "POST", {"sandbox_id": "existing-sid"}, self.mutation)
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(raw)["sandbox_id"], "existing-sid")
        self.assertEqual(self.terminals.calls, [("open", "existing-sid", 100, 30)])

    def test_terminal_input_rejects_nontext_large_utf8_and_surrogate(self):
        for body in [{}, {"data": None}, {"data": 12}, {"data": ["x"]},
                     {"data": "\ud800"}, {"data": "ok", "run": True}]:
            with self.subTest(kind=type(body.get("data")).__name__):
                self.assertEqual(self.request("/api/terminals/id/input", "POST", body, self.mutation)[0], 400)
        # Stay below the HTTP body cap while exceeding the UTF-8 input cap.
        oversized_input = json.dumps({"data": "\u4e2d" * 22000}, ensure_ascii=False).encode()
        self.assertEqual(self.request("/api/terminals/id/input", "POST", oversized_input, self.mutation)[0], 400)
        self.assertEqual(self.terminals.calls, [])
        self.assertEqual(self.request("/api/terminals/id/input", "POST", {"data": "echo test\n\u0003"}, self.mutation)[0], 200)
        self.assertEqual(self.terminals.calls, [("write", "id", "echo test\n\u0003")])

    def test_resize_and_close_only_have_terminal_semantics(self):
        for body in [{}, {"cols": 100, "rows": False}, {"cols": 401, "rows": 30},
                     {"cols": 100, "rows": 30, "signal": 9}]:
            self.assertEqual(self.request("/api/terminals/id/resize", "POST", body, self.mutation)[0], 400)
        self.assertEqual(self.request("/api/terminals/id", "DELETE", {"delete_sandbox": True}, self.mutation)[0], 400)
        self.assertEqual(self.terminals.calls, [])
        self.assertEqual(self.request("/api/terminals/id/resize", "POST", {"cols": 120, "rows": 40}, self.mutation)[0], 200)
        self.assertEqual(self.request("/api/terminals/id", "DELETE", {}, self.mutation)[0], 200)
        self.assertEqual(self.terminals.calls, [("resize", "id", 120, 40), ("close", "id")])

    def test_queries_are_single_bounded_cursor_and_other_paths_literal(self):
        bad = ["/api/sandboxes?cursor=a&cursor=b", "/api/sandboxes?url=https://other",
               "/api/sandboxes?cursor=%0d%0a", "/api/sandboxes?cursor=" + "a" * 4097,
               "/api/terminals/id?cursor=-1", "/api/terminals/id?cursor=abc",
               "/api/terminals/id?cursor=9007199254740992", "/api/health?cursor=x", "/app.js?url=x"]
        for path in bad:
            with self.subTest(path=path[:80]):
                self.assertEqual(self.request(path)[0], 400)
        for path in ["/../provider.py", "/%2e%2e/provider.py", "/api/terminals/" + "a" * 129,
                     "/api/terminals/id%2finput", "/volc/api/health", "/tencent/api/health", "/other"]:
            self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.terminals.calls, [])
        self.assertEqual(self.request("/api/sandboxes?cursor=a%2Bb%2F")[0], 200)
        self.assertEqual(self.request("/api/terminals/id?cursor=17")[0], 200)
        self.assertEqual(self.terminals.calls, [("inventory", "a+b/"), ("read", "id", 17)])

    def test_sandbox_lifecycle_and_benchmark_routes_do_not_exist(self):
        for method, path in [("POST", "/api/sandboxes"), ("DELETE", "/api/sandboxes/existing-sid"),
                             ("POST", "/api/sandboxes/existing-sid/resume"),
                             ("POST", "/api/templates"), ("POST", "/api/jobs")]:
            self.assertEqual(self.request(path, method, {}, self.mutation)[0], 404)
        self.assertEqual(self.terminals.calls, [])

    def test_static_mime_csp_head_and_api_head(self):
        for path, ctype in [("/", "text/html"), ("/index.html", "text/html"),
                            ("/app.js", "text/javascript"), ("/style.css", "text/css")]:
            status, headers, raw = self.request(path)
            self.assertEqual(status, 200)
            self.assertTrue(headers["Content-Type"].startswith(ctype))
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertIn("frame-ancestors 'self'", headers["Content-Security-Policy"])
            self.assertNotIn("unsafe-inline", headers["Content-Security-Policy"])
            self.assertNotIn(self.token.encode(), raw)
            status, head_headers, head_raw = self.request(path, "HEAD")
            self.assertEqual(status, 200)
            self.assertEqual(head_raw, b"")
            self.assertEqual(head_headers["Content-Length"], str(len(raw)))
        status, _, raw = self.request("/api/health", "HEAD")
        self.assertEqual((status, raw), (200, b""))
        self.assertEqual(self.terminals.calls, [])

    def test_backend_errors_do_not_leak_details_and_input_is_not_retried(self):
        with patch.object(self.terminals, "write", side_effect=Error("terminal_input_unconfirmed", 502)) as write:
            status, _, raw = self.request("/api/terminals/id/input", "POST", {"data": "command\n"}, self.mutation)
            self.assertEqual(status, 502)
            self.assertEqual(json.loads(raw), {"error": "terminal_input_unconfirmed"})
            write.assert_called_once_with("id", "command\n")
        with patch.object(self.terminals, "inventory", side_effect=RuntimeError("PRIVATE_CLOUD_SECRET")):
            status, _, raw = self.request("/api/sandboxes")
            self.assertEqual(status, 500)
            self.assertEqual(json.loads(raw), {"error": "internal_error"})
            self.assertNotIn(b"PRIVATE_CLOUD_SECRET", raw)


if __name__ == "__main__":
    unittest.main()
