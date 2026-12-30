"""A stand-in for ballchasing.com on 127.0.0.1: the two calls of its public API that Backpost makes (Ping and Upload,
API version 2026-11), with the answers that its documentation gives. No test calls the real site."""
import contextlib
import email.parser
import email.policy
import hashlib
import http.server
import json
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

KEY = "made-up-upload-key-0123456789"
QUOTA_429 = (429, {}, {"max_uploads": 10, "window": "day",
                       "error": "You have reached your daily upload quota of 10 replays. Please try again tomorrow."})
NO_ANSWER = "no answer"  # the server keeps the replay and closes the line without an answer
NO_HTTP = "no HTTP"  # the server keeps the replay, and what comes back is not HTTP
CUT_ERROR = "cut error"  # a 500 with a chunked body that ends before its final chunk


class ShareServer(http.server.ThreadingHTTPServer):
    """`requests`: "GET /api/" and "POST /api/v2/upload?visibility=public", in order, as each one starts.
    `replays`: each stored replay (name, query, parts, data). `cut`: the bytes of each body that ended early.
    `day` and `week`: [used, max] of the two upload windows.
    `answers`: the next answers in place of the usual ones, by method: (status, headers, body), NO_ANSWER, NO_HTTP or
    CUT_ERROR."""

    daemon_threads = True

    def __init__(self, clock):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.clock = clock
        self.keys = {KEY}
        self.day, self.week = [0, 10], [0, 50]
        self.requests, self.replays, self.cut = [], [], []
        self.answers = {"GET": [], "POST": []}
        self.api = f"http://127.0.0.1:{self.server_port}/api"

    @property
    def names(self):
        return [r.name for r in self.replays]

    def ping(self):
        quota = {name: {"used": used, "max": most} for name, (used, most) in
                 (("uploads_in_24h", self.day), ("uploads_in_7d", self.week))}
        return 200, {}, {"name": "Player", "steam_id": "76561190000000042", "type": "regular", "quota": quota}

    def upload(self, query, content_type, body):
        message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + body)
        parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
        if "file" not in parts:
            return 400, {}, {"error": "no files in request"}
        data = parts["file"].get_payload(decode=True)
        name = f"stored-{hashlib.sha256(data).hexdigest()[:12]}"
        if any(r.data == data for r in self.replays):
            return 409, {}, {"id": name, "location": f"{self.api}/{name}", "error": "duplicate replay"}
        if self.day[0] >= self.day[1] or self.week[0] >= self.week[1]:
            return QUOTA_429
        self.day[0] += 1
        self.week[0] += 1
        self.replays.append(SimpleNamespace(name=parts["file"].get_filename(), query=parse_qs(query),
                                            parts=sorted(parts), data=data))
        return 201, {}, {"id": name, "location": f"{self.api}/{name}"}


class _Handler(http.server.BaseHTTPRequestHandler):
    def _go(self):
        server = self.server
        server.requests.append(f"{self.command} {self.path}")
        size = int(self.headers.get("Content-Length") or 0)
        try:
            body = self.rfile.read(size)
        except ConnectionError:
            body = b""
        self.close_connection = True
        if len(body) < size:
            server.cut.append(len(body))
            return
        queue = server.answers[self.command]
        answer = queue.pop(0) if queue else None
        if answer == CUT_ERROR:
            self.wfile.write(b'HTTP/1.1 500 Internal Server Error\r\nTransfer-Encoding: chunked\r\n\r\n10\r\n{"error":\r\n')
            return
        if answer in (None, NO_ANSWER, NO_HTTP):
            usual = self._usual(body)
            if answer == NO_HTTP:
                self.wfile.write(b"no HTTP\r\n\r\n")
            if answer is not None:
                return
            answer = usual
        status, headers, reply = answer
        raw = json.dumps(reply).encode("utf-8")
        self.send_response(status)
        for name, value in {**headers, "Content-Type": "application/json", "Content-Length": str(len(raw))}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def _usual(self, body):
        url = urlsplit(self.path)
        if self.headers.get("Authorization") not in self.server.keys:
            return 401, {}, {"error": "invalid API key"}
        if (self.command, url.path) == ("GET", "/api/"):
            return self.server.ping()
        if (self.command, url.path) == ("POST", "/api/v2/upload"):
            return self.server.upload(url.query, self.headers["Content-Type"], body)
        return 404, {}, {"error": "not found"}

    do_GET = do_POST = _go

    def date_time_string(self, timestamp=None):
        return super().date_time_string(self.server.clock() if timestamp is None else timestamp)

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def share_server(clock):
    """`clock()`: the site's time, in epoch seconds, for the Date header."""
    server = ShareServer(clock)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(10)
