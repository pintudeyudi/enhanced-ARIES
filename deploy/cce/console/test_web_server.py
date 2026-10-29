"""Run on Linux only: python3 -m unittest -v test_web_server.py.

Tests use a local loopback HTTP server and temporary static fixtures only. They
never access ARIES, Kubernetes, model APIs, or cloud sandbox services.
"""
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from web_server import MAX_STATIC_BYTES, make_server


@unittest.skipUnless(sys.platform.startswith("linux"), "Deployment validation runs on Linux")
class StaticServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "web"
        self.root.mkdir()
        self.files = {
            "index.html": b"<!doctype html><title>Dashboard</title>",
            "app.js": b"const message = 'dashboard';\n",
            "style.css": b"body { color: #102725; }\n",
        }
        for name, body in self.files.items():
            (self.root / name).write_bytes(body)
        self.server = make_server(self.root, port=0, host="127.0.0.1")
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def request(self, path, method="GET", body=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=2)
        try:
            connection.request(method, path, body=body)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_static_routes_and_types_are_exact(self):
        types = {"index.html": "text/html; charset=utf-8",
                 "app.js": "application/javascript; charset=utf-8",
                 "style.css": "text/css; charset=utf-8"}
        for name, expected in self.files.items():
            with self.subTest(name=name):
                status, headers, body = self.request("/" + name + "?version=42")
                self.assertEqual(status, 200)
                self.assertEqual(body, expected)
                self.assertEqual(headers["Content-Type"], types[name])
                self.assertEqual(int(headers["Content-Length"]), len(body))
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.request("/")[2], self.files["index.html"])

    def test_health_is_static_service_only(self):
        status, _, body = self.request("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "service": "aries-console-web"})

    def test_head_has_content_length_without_body(self):
        for path in ("/", "/app.js", "/healthz", "/unknown"):
            with self.subTest(path=path):
                get_status, get_headers, _ = self.request(path)
                status, headers, body = self.request(path, "HEAD")
                self.assertEqual(status, get_status)
                self.assertEqual(headers["Content-Length"], get_headers["Content-Length"])
                self.assertEqual(body, b"")

    def test_no_api_fallback_or_directory_listing(self):
        (self.root / "private.txt").write_text("private operator data")
        for path in ("/api", "/api/state", "/api/runs", "/api/health", "/private.txt",
                     "/directory/", "/console/", "/favicon.ico", "/app.js/"):
            with self.subTest(path=path):
                status, _, body = self.request(path)
                self.assertEqual(status, 404)
                self.assertNotIn(b"private operator data", body)
                self.assertNotIn(self.files["index.html"], body)

    def test_traversal_and_control_paths_are_rejected(self):
        for path in ("/../app.js", "/./app.js", "/%2e%2e/app.js", "/%2e/app.js",
                     "/x/%2e%2e/app.js", "/%2f..%2fapp.js", "/app.js%00",
                     "/app.js%5c..", "/%0aapp.js", "/%7fapp.js", "/%ff",
                     "http://untrusted.example/app.js", "//app.js"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 400)
        # Double encoding is not interpreted a second time or normalized to a route.
        self.assertEqual(self.request("/%252e%252e/app.js")[0], 404)

    def test_projected_configmap_symlinks_work_with_atomic_data_link_change(self):
        first, second = self.root / "..2026-first", self.root / "..2026-second"
        first.mkdir()
        second.mkdir()
        (first / "app.js").write_bytes(b"first revision")
        (second / "app.js").write_bytes(b"second revision")
        (self.root / "app.js").unlink()
        (self.root / "..data").symlink_to(first.name, target_is_directory=True)
        (self.root / "app.js").symlink_to("..data/app.js")
        self.assertEqual(self.request("/app.js")[2], b"first revision")
        (self.root / "..new-data").symlink_to(second.name, target_is_directory=True)
        os.replace(self.root / "..new-data", self.root / "..data")
        self.assertEqual(self.request("/app.js")[2], b"second revision")
        self.assertEqual(self.request("/..data/app.js")[0], 404)

    def test_outside_symlink_target_is_rejected(self):
        outside = self.base / "secret.txt"
        outside.write_text("must never be served")
        (self.root / "app.js").unlink()
        (self.root / "app.js").symlink_to(outside)
        status, _, body = self.request("/app.js")
        self.assertEqual(status, 403)
        self.assertNotIn(b"must never be served", body)
        self.assertNotIn(str(outside).encode(), body)

    def test_missing_loop_directory_and_special_files_are_rejected(self):
        path = self.root / "app.js"
        path.unlink()
        self.assertEqual(self.request("/app.js")[0], 404)
        path.symlink_to("app.js")
        self.assertEqual(self.request("/app.js")[0], 404)
        path.unlink()
        path.mkdir()
        self.assertEqual(self.request("/app.js")[0], 404)
        path.rmdir()
        os.mkfifo(path)
        self.assertEqual(self.request("/app.js")[0], 404)

    def test_oversized_file_is_rejected_before_reading(self):
        with (self.root / "app.js").open("wb") as stream:
            stream.truncate(MAX_STATIC_BYTES + 1)
        self.assertEqual(self.request("/app.js")[0], 413)

    def test_unsafe_methods_are_denied_and_do_not_modify_files(self):
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"):
            with self.subTest(method=method):
                status, headers, body = self.request("/api/runs", method, body=b'{"prompt":"never execute"}')
                self.assertEqual(status, 405)
                self.assertEqual(headers["Allow"], "GET, HEAD")
                self.assertEqual(headers["Connection"], "close")
                self.assertEqual(json.loads(body)["error"], "Method not allowed")
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, self.files)


if __name__ == "__main__":
    unittest.main()
