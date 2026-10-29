#!/usr/bin/env python3
"""Static dashboard service, independent of the ARIES executor.

Caddy authenticates the public /console route and removes that prefix before
forwarding static requests here. /console/api requests go directly to the
executor service; this process never starts tasks or reads execution state.
Only the three operator-provided frontend files are served. Kubernetes
ConfigMap projection symlinks are supported when their target stays in the
read-only web mount. This service needs no credentials or service-account token.
"""
import http.server
import json
import os
from pathlib import Path
import signal
import stat
import threading
import urllib.parse


STATIC_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}
MAX_STATIC_BYTES = 4 * 1024 * 1024
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
)


class StaticError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message
        super().__init__(message)


def read_static(root, name):
    """Read a bounded, regular, whitelisted file within a trusted read-only mount."""
    if name not in STATIC_TYPES:
        raise StaticError(404, "Not found")
    root = Path(root).resolve(strict=True)
    try:
        path = (root / name).resolve(strict=True)
    except (OSError, RuntimeError):
        raise StaticError(404, "Not found") from None
    if not path.is_relative_to(root):
        raise StaticError(403, "Forbidden")
    try:
        # Resolve the ConfigMap link first, then reject a replacement leaf link.
        # O_NONBLOCK also prevents a special file from blocking before fstat.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            raise StaticError(404, "Not found")
        with os.fdopen(fd, "rb") as stream:
            if info.st_size > MAX_STATIC_BYTES:
                raise StaticError(413, "File too large")
            body = stream.read(MAX_STATIC_BYTES + 1)
            if len(body) > MAX_STATIC_BYTES:
                raise StaticError(413, "File too large")
            return body
    except OSError:
        raise StaticError(404, "Not found") from None


class StaticHandler(http.server.BaseHTTPRequestHandler):
    # A static request never needs a persistent connection or an unread body.
    protocol_version = "HTTP/1.0"
    server_version = "AriesConsoleWeb"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, fmt, *args):
        # Do not log query strings, headers, or accidentally supplied credentials.
        pass

    def send(self, status, body, content_type="application/json; charset=utf-8", extra=None):
        if not isinstance(body, bytes):
            body = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        self.send_header("Connection", "close")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            self.wfile.write(body)

    def route(self):
        # BaseHTTPRequestHandler normalizes leading // to /. Reject that form
        # explicitly so routing still accepts only the original exact paths.
        if self.requestline.split()[1].startswith("//"):
            raise StaticError(400, "Invalid path")
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path, errors="strict")
        except (ValueError, UnicodeError):
            raise StaticError(400, "Invalid path") from None
        if (parsed.scheme or parsed.netloc or not path.startswith("/")
                or "\\" in path or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
                or any(part in {".", ".."} for part in path.split("/"))):
            raise StaticError(400, "Invalid path")
        return path

    def do_GET(self):
        try:
            path = self.route()
            if path == "/healthz":
                return self.send(200, {"ok": True, "service": "aries-console-web"})
            names = {"/": "index.html", **{"/" + name: name for name in STATIC_TYPES}}
            name = names.get(path)
            if name is None:
                raise StaticError(404, "Not found")
            return self.send(200, read_static(self.server.web_root, name), STATIC_TYPES[name])
        except StaticError as exc:
            self.send(exc.status, {"error": exc.message})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            self.send(500, {"error": "Static service unavailable"})

    do_HEAD = do_GET

    def deny_method(self):
        self.send(405, {"error": "Method not allowed"}, extra={"Allow": "GET, HEAD"})

    do_POST = deny_method
    do_PUT = deny_method
    do_PATCH = deny_method
    do_DELETE = deny_method
    do_OPTIONS = deny_method
    do_TRACE = deny_method
    do_CONNECT = deny_method


def make_server(web_root, port=8088, host="0.0.0.0"):
    root = Path(web_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("ARIES_CONSOLE_WEB must be a directory")
    server = http.server.ThreadingHTTPServer((host, port), StaticHandler)
    server.web_root = root
    server.daemon_threads = True
    return server


def main():
    server = make_server(os.environ.get("ARIES_CONSOLE_WEB", "/console/web"),
                         int(os.environ.get("ARIES_CONSOLE_PORT", "8088")))
    stopping = threading.Event()

    def stop(signum, frame):
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
