"""Stateless MCP POST and profile-scoped legacy SSE on loopback."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Empty, Full, Queue
import secrets
import threading
from urllib.parse import parse_qs, urlsplit

from docs_hub_mcp.http_profiles import load_profiles
from docs_hub_mcp.server import _jsonrpc_error

MAX_BODY = 4 * 1024 * 1024
METHODS = "POST, DELETE, OPTIONS"
ROUTES = {"", "mcp", "sse", "messages"}


class BridgeServer(ThreadingHTTPServer):
    def __init__(self, address, profiles, public_host="", prefix=""):
        if address[0] != "127.0.0.1":
            raise ValueError("Loopback binding required")
        self.profiles = profiles
        self.prefix = prefix.rstrip("/")
        self.sessions = {}
        self.session_lock = threading.Lock()
        self.credentials = tuple(p.token_store.get_token() for p in profiles.values())
        self.credentials += tuple(p.bearer for p in profiles.values())
        self.public_host = public_host
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        # No default tracebacks containing request data.
        pass

    def encode(self, payload):
        value = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        for token in self.credentials:
            value = value.replace(token, "[REDACTED]")
        return value.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    timeout = 35

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._reply(code)

    def _reply(self, status, data=b"", allow=None):
        self.send_response(status)
        if data:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        if allow:
            self.send_header("Allow", allow)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _trusted(self):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        public = self.server.public_host
        if public:
            hosts.update({public, f"{public}:443"})
        origins = {"http://" + h for h in hosts if h.endswith(f":{port}")}
        if public:
            origins.add("https://" + public)
        return (
            self.headers.get_all("Host") and len(self.headers.get_all("Host")) == 1
            and self.headers["Host"] in hosts
            and all(x in origins for x in self.headers.get_all("Origin", []))
        )

    def _route(self):
        if not self._trusted():
            return self._reply(403)
        url = urlsplit(self.path)
        path = url.path.rstrip("/")
        prefix = self.server.prefix
        if prefix and path.startswith(prefix + "/"):
            path = path[len(prefix):]
        if path == "/healthz" and self.command == "GET":
            return self._reply(200, self.server.encode({
                "ok": True,
            }))
        name, _, route = path.lstrip("/").partition("/")
        if name not in self.server.profiles or route not in ROUTES:
            return self._reply(404)
        if self.command == "OPTIONS":
            return self._reply(204, allow="GET, POST, DELETE, OPTIONS")
        auth = self.headers.get_all("Authorization", [])
        expected = "Bearer " + self.server.profiles[name].bearer
        if len(auth) != 1 or not secrets.compare_digest(auth[0].encode(), expected.encode()):
            return self._reply(401)
        if self.command == "GET" and route == "sse":
            return self._stream(name)
        if self.command == "DELETE" and route in ("", "mcp"):
            return self._reply(204)
        if self.command != "POST" or route == "sse":
            return self._reply(405, allow="GET, OPTIONS" if route == "sse" else METHODS)
        queue = None
        if route == "messages":
            sid = parse_qs(url.query).get("sessionId", [""])[0]
            with self.server.session_lock:
                queue = self.server.sessions.get((name, sid))
            if queue is None:
                return self._reply(404)
        return self._post(name, queue)

    do_GET = do_POST = do_DELETE = do_OPTIONS = _route

    def _post(self, name, queue):
        if self.headers.get_content_type() != "application/json":
            return self._reply(415)
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or "Transfer-Encoding" in self.headers:
            return self._reply(411)
        if not lengths[0].isdecimal() or len(lengths[0]) > 9:
            return self._reply(400)
        size = int(lengths[0])
        if not 0 < size <= MAX_BODY:
            return self._reply(413)
        try:
            message = json.loads(self.rfile.read(size).decode("utf-8"))
        except (ValueError, RecursionError):
            return self._reply(400, self.server.encode(_jsonrpc_error(None, -32700, "Parse error")))
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            return self._reply(400, self.server.encode(_jsonrpc_error(None, -32600, "Invalid request")))
        if "id" not in message and not message["method"].startswith("notifications/"):
            return self._reply(400)
        try:
            response = self.server.profiles[name].handle_message(message)
            if response is None:
                return self._reply(202)
            data = self.server.encode(response)
        except (ValueError, TypeError, RecursionError):
            return self._reply(400)
        if queue is None:
            return self._reply(200, data)
        try:
            queue.put_nowait(data)
        except Full:
            return self._reply(503)
        self._reply(202)

    def _stream(self, name):
        sid, queue = secrets.token_urlsafe(24), Queue(maxsize=16)
        with self.server.session_lock:
            if len(self.server.sessions) >= 32:
                return self._reply(503)
            self.server.sessions[name, sid] = queue
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            endpoint = f"{self.server.prefix}/{name}/messages?sessionId={sid}"
            self.wfile.write(f"event: endpoint\ndata: {endpoint}\n\n".encode())
            while True:
                self.wfile.flush()
                try:
                    data = queue.get(timeout=12)
                except Empty:
                    self.wfile.write(b": keepalive\n\n")
                else:
                    self.wfile.write(b"event: message\ndata: " + data + b"\n\n")
        finally:
            with self.server.session_lock:
                self.server.sessions.pop((name, sid), None)


def main():
    profiles = load_profiles(os.environ["DOCS_HUB_PROFILES"], os.environ["DOCS_HUB_GATEWAY_URL"])
    with BridgeServer(("127.0.0.1", int(os.getenv("DOCS_HUB_HTTP_PORT", "8790"))), profiles) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
