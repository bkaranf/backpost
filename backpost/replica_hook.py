"""The replica harness reaches the app page through this hook (WebView2 opens no DevTools socket any more).

Only backpost/app.py (and backpost/debriefwin.py) use it, and only under BACKPOST_REPLICA=1: a loopback HTTP server on an ephemeral port,
guarded by a random token, that runs a script in the app window through `window.evaluate_js`. The port and token
go to `<temp>/backpost-replica-hook.json`; the replica sandbox sets TEMP inside the sandbox (tools/replica.py env).

Request: `POST /eval`, header `X-Replica-Token`, JSON body `{"script": "<js>", "timeout": <seconds, default 20>}`.
Reply 200 with `{"ok": true, "value": <json>}` or `{"ok": false, "error": "<text>"}`; 403 for a missing or wrong
token (the window never sees the script), 404 for any other path or method, 400 for any other body.

The debrief host (backpost/debriefwin.py main) serves the same hook for its pill, sheet and lobby pages through
`start_debrief` (only under BACKPOST_REPLICA=1; file `backpost-replica-hook-debrief.json`); its body names the page
with `"surface": "pill" | "sheet" | "lobby"`.

After a reply the hook ends its send side and reads off what the caller still sends until the caller closes
(LINGER_S, LINGER_BYTES), then closes."""
from __future__ import annotations

import hmac
import io
import json
import os
import secrets
import socket
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOOK_FILE = "backpost-replica-hook.json"
DEBRIEF_HOOK_FILE = "backpost-replica-hook-debrief.json"  # The debrief host's pages
THREAD_NAME = "backpost-replica-hook"
DEFAULT_TIMEOUT = 20.0
MAX_BODY = 8 * 1024 * 1024
MAX_LENGTH_DIGITS = 10  # A longer Content-Length gets a 400 and no body read
REQUEST_TIMEOUT_S = 5.0  # One deadline for the request line, headers and body (read at call time)
LINGER_S = 2.0  # After a reply, the longest wait for the caller's close (read at call time)
LINGER_BYTES = MAX_BODY  # After a reply, the most bytes read off before the close (read at call time)
POLL_S = 0.01  # serve_forever poll: stop() returns within it (replica sandbox only, so the idle wakeups are fine)

# The page itself builds the envelope, so a throw or a rejection is told apart from a value (pywebview hands both
# to the callback unmarked, window.py:465-469). The caller's script runs through indirect eval (global scope) and
# its value is awaited. The envelope travels as JSON text: JSON.stringify fails loudly on a value that is not JSON.
_WRAP = """(async function () {
  try {
    var v = await (0, eval)(%s);
    return JSON.stringify({ok: true, value: v === undefined ? null : v});
  } catch (e) {
    var m;
    try { m = (e && e.message !== undefined) ? (e.name ? e.name + ": " : "") + e.message : String(e); }
    catch (e2) { m = "unprintable error"; }
    return JSON.stringify({ok: false, error: m});
  }
})()"""


def wrap(script: str) -> str:
    """The script the window runs: a promise of the envelope as JSON text; the caller's script is embedded as
    `json.dumps(script)`."""
    return _WRAP % json.dumps(script)


def _envelope(answer) -> dict:
    """The envelope from what the window answered (a dict or JSON text); ValueError when it is not one."""
    if isinstance(answer, (str, bytes, bytearray)):
        answer = json.loads(answer)
    if not isinstance(answer, dict) or not isinstance(answer.get("ok"), bool):
        raise ValueError(f"a {type(answer).__name__}, not an envelope")
    if answer["ok"]:
        return {"ok": True, "value": answer.get("value")}
    return {"ok": False, "error": str(answer.get("error"))}


def evaluate(window, script: str, timeout: float) -> dict:
    """Run `script` in `window` and return the envelope. `evaluate_js` runs on its own thread: it blocks until
    the page is ready, and the timeout covers that wait too. The wrapped script is always a promise, so the
    answer comes through the callback (pywebview window.py:461-471); the direct return value is not read."""
    done = threading.Event()
    box = {}

    def answered(answer):
        if done.is_set():
            return
        try:
            box["env"] = _envelope(answer)
        except ValueError as exc:
            box["env"] = {"ok": False, "error": f"no envelope from the page: {type(exc).__name__}: {exc}"}
        done.set()

    def work():
        try:
            window.evaluate_js(wrap(script), answered)
        except Exception as exc:  # the window is gone, the page is not loaded, pywebview raised
            if not done.is_set():
                box["env"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                done.set()

    threading.Thread(target=work, name=THREAD_NAME + "-eval", daemon=True).start()
    if not done.wait(timeout):
        return {"ok": False, "error": "timeout"}
    return box["env"]


class Hook:
    def __init__(self, server, thread, token: str, path: Path, log, prefix: str = "app"):
        self._server, self._thread, self._lock, self._stopped = server, thread, threading.Lock(), False
        self._log, self._prefix = log, prefix
        self.port, self.token, self.path = server.server_address[1], token, path

    def stop(self) -> None:
        """Close the server; remove the file only if it still names this hook's token. A second call is harmless.
        A failure is logged (never the token) and does not stop the app's exit."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        try:
            self._server.shutdown()
            self._server.server_close()
        except Exception as exc:
            self._log(f"{self._prefix}: replica hook close failed: {type(exc).__name__}: {exc}")
        if not self.path.is_file():
            return  # already gone (a sandbox teardown, a start that never wrote it)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("token") == self.token:
                self.path.unlink()
        except (OSError, ValueError) as exc:
            self._log(f"{self._prefix}: replica hook file not removed: {type(exc).__name__}")


class _DeadlineReader(io.RawIOBase):
    """The socket's read side under one deadline. A socket timeout counts per recv, so each recv gets only
    the time left; past the deadline the read raises TimeoutError. `deadline = None` ends it."""

    def __init__(self, sock, deadline: float):
        super().__init__()
        self._sock, self.deadline = sock, deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if self.deadline is not None:
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("request deadline")
            self._sock.settimeout(left)
        return self._sock.recv_into(buffer)


def _handler(window, token: str, log, prefix: str = "app"):
    """`window` is one window, or (the debrief host) a {surface: window} mapping the body's "surface" picks."""
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"  # one request per connection

        def log_message(self, *args):  # no stderr in the frozen app; nothing about a request is logged
            pass

        def setup(self):
            self._replied = False  # Set when a reply's head is on the wire; finish() then lingers
            super().setup()
            self.rfile.close()  # the stdlib reader: left open it would keep the socket open past its close
            self._reader = _DeadlineReader(self.connection, time.monotonic() + REQUEST_TIMEOUT_S)
            # Pin 8 KiB: Python 3.15 raised io.DEFAULT_BUFFER_SIZE to 128 KiB, which over-reads unread bodies before _linger() can enforce LINGER_BYTES.
            self.rfile = io.BufferedReader(self._reader, buffer_size=8192)

        def _read_done(self) -> None:
            """The deadline ends here: the token check, the evaluate and the reply are outside it."""
            self._reader.deadline = None
            self.connection.settimeout(None)

        def end_headers(self):
            super().end_headers()
            self._replied = True  # every reply: _reply and the stdlib's send_error

        def finish(self):
            super().finish()
            if self._replied:
                self._linger()

        def _linger(self) -> None:
            """A reply can go out before the body is read (no usable length, a length over MAX_BODY, a 403, a
            404), and the caller may send the body after it. A closed socket answers such bytes with a reset, and on
            Windows the reset drops the reply the caller has not read yet (WinError 10053). So end the send side
            (the caller sees the reply end), read off what comes until the caller closes, at most LINGER_BYTES
            bytes and LINGER_S seconds; socketserver closes the socket after this."""
            sock, dropped = self.connection, 0
            deadline = time.monotonic() + LINGER_S
            try:
                sock.shutdown(socket.SHUT_WR)
                while dropped <= LINGER_BYTES:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError("linger deadline")
                    sock.settimeout(left)
                    chunk = sock.recv(65536)
                    if not chunk:
                        return  # the caller closed: nothing is left unread, the close sends no reset
                    dropped += len(chunk)
                why = "size cap"
            except OSError as exc:  # the time cap (TimeoutError), or the caller reset or went away
                why = type(exc).__name__
            log(f"{prefix}: replica hook linger cut: {why}")

        def parse_request(self):
            try:
                return super().parse_request()
            except OSError as exc:  # headers not ended by the deadline (the stdlib would swallow it unlogged)
                log(f"{prefix}: replica hook request not read: {type(exc).__name__}")
                self.close_connection = True
                return False

        def _reply(self, status: int, body: dict | None = None) -> None:
            raw = json.dumps(body if body is not None else {"ok": False, "error": f"http {status}"}).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except OSError as exc:  # the caller hung up
                log(f"{prefix}: replica hook reply {status} not sent: {type(exc).__name__}")

        def _other(self):
            self._read_done()
            self._reply(404)
        do_GET = do_PUT = do_DELETE = do_HEAD = do_OPTIONS = do_PATCH = _other

        def do_POST(self):
            if self.path != "/eval":
                self._read_done()
                return self._reply(404)
            # The body is drained first (bounded), never parsed: a reply sent over unread bytes resets the socket
            # on Windows and the caller would lose the 403. A body not read here is read off after the reply
            # (_linger).
            size = self.headers.get("Content-Length") or ""
            # More than MAX_LENGTH_DIGITS digits is never converted (int() raises past 4300) and reads no body.
            digits = size.isascii() and size.isdigit() and len(size) <= MAX_LENGTH_DIGITS
            length = int(size) if digits else 0
            raw = None
            if 0 < length <= MAX_BODY:
                try:
                    raw = self.rfile.read(length)  # under the request deadline
                except OSError as exc:  # the caller hung up or sent no body in time: nobody to reply to
                    log(f"{prefix}: replica hook request not read: {type(exc).__name__}")
                    return None
            self._read_done()
            given = self.headers.get("X-Replica-Token") or ""
            if not hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8")):
                return self._reply(403)  # before the body is parsed: the window never sees the script
            try:
                if raw is None:
                    raise ValueError("length")
                body = json.loads(raw.decode("utf-8"))
                script = body["script"] if isinstance(body, dict) else None
                timeout = body.get("timeout", DEFAULT_TIMEOUT) if isinstance(body, dict) else None
                if (not isinstance(script, str) or isinstance(timeout, bool)
                        or not isinstance(timeout, (int, float)) or not 0 < timeout < float("inf")):
                    raise ValueError("body")
                target = window
                if isinstance(window, dict):  # The debrief host's pages by name
                    target = window.get(body.get("surface")) if isinstance(body.get("surface"), str) else None
                    if target is None:
                        raise KeyError("surface")
            except (ValueError, KeyError) as exc:  # the type only: the text could quote the script
                return self._reply(400, {"ok": False, "error": f"bad request: {type(exc).__name__}"})
            self._reply(200, evaluate(target, script, float(timeout)))

    return Handler


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows SO_REUSEADDR would let another socket share the port
    daemon_threads = True


def start(window, log, temp_dir=None, *, hook_file: str = HOOK_FILE, prefix: str = "app") -> Hook:
    """Serve the hook for `window` on 127.0.0.1, write the hook file and log one line (never the token)."""
    token = secrets.token_urlsafe(32)
    server = _Server(("127.0.0.1", 0), _handler(window, token, log, prefix))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": POLL_S},
                              name=THREAD_NAME, daemon=True)
    thread.start()
    path = Path(temp_dir if temp_dir is not None else tempfile.gettempdir()) / hook_file
    hook = Hook(server, thread, token, path, log, prefix)
    try:
        tmp = path.with_name(f"{hook_file}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"port": hook.port, "token": token, "pid": os.getpid()}), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        hook.stop()
        raise
    log(f"{prefix}: replica hook on")
    return hook


def start_debrief(windows: dict, log, temp_dir=None) -> Hook | None:
    """The debrief host's hook ({"pill", "sheet", "lobby"} windows) for the replica harness, which reads the
    pages' drawn text through it. None (nothing opened, nothing logged) unless BACKPOST_REPLICA=1; a failed start is
    one log line and the host runs on."""
    if os.environ.get("BACKPOST_REPLICA") != "1":
        return None
    try:
        return start(windows, log, temp_dir, hook_file=DEBRIEF_HOOK_FILE, prefix="debrief")
    except Exception as exc:
        log(f"debrief: replica hook not started: {type(exc).__name__}: {exc}")
        return None
