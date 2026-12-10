"""Duplicate Sweep local web server.

Runs only on this computer (127.0.0.1), behind a per-session key, and shows
the one-screen app in the default browser. No account, no cloud, nothing
leaves the PC.

Hardening rules:
- Binds to 127.0.0.1 only and refuses requests from any other address.
- Every request needs the per-session key, compared in constant time; the
  page passes it in a header for API calls so it does not linger in the
  browser history. Malformed keys fail closed.
- Request framing is strict: no chunked bodies, one Content-Length, bodies
  capped at 64 KB, connections time out, and request handlers are bounded.
- The server only ever scans a folder the user typed, only sweeps the scan
  it just made, only undoes its own current holding folder, and only opens
  that same holding folder after re-validating it. It takes no other paths
  from the network.
- Recovery survives restarts: scanning a folder that already has a holding
  folder with our journal makes "Put everything back" available again.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import core, ui

MAX_BODY = 64 * 1024
MAX_WORKERS = 8
VERSION = "1.0.1"
KEY_HEADER = "X-Duplicate-Sweep-Key"


class _Cancelled(Exception):
    pass


def _folder_shortcuts():
    """Sensible starting folders for the chips row."""
    home = os.path.expanduser("~")
    out = []
    onedrive = os.environ.get("OneDrive") or os.path.join(home, "OneDrive")
    for label, path in (
        ("OneDrive", onedrive),
        ("Documents", os.path.join(home, "Documents")),
        ("Pictures", os.path.join(home, "Pictures")),
        ("Downloads", os.path.join(home, "Downloads")),
    ):
        if os.path.isdir(path):
            out.append({"label": label, "path": os.path.normpath(path)})
    return out


class _State:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = "idle"
        self.stage = ""
        self.files_seen = 0
        self.total = 0
        self.done = 0
        self.result = None
        self.error = None
        self.holding = None        # current holding folder we may undo
        self._cancel = False
        self._scan = None          # last core.ScanResult
        self._scan_root = None
        self.generation = None
        self.manual_holding = False
        self._busy = False         # a background job is running

    def snapshot(self):
        with self.lock:
            return {
                "state": self.state,
                "stage": self.stage,
                "files_seen": self.files_seen,
                "total": self.total,
                "done": self.done,
                "result": self.result,
                "error": self.error,
                "holding": self.holding,
                "manual_holding": self.manual_holding,
                "folder": self._scan_root,
                "generation": self.generation,
            }


def _key_matches(given, key) -> bool:
    """Constant-time key check that fails closed on anything unusual."""
    try:
        if not isinstance(given, str) or not given:
            return False
        return isinstance(key, str) and hmac.compare_digest(given.encode("ascii"), key.encode("ascii"))
    except (TypeError, ValueError, UnicodeEncodeError):
        return False


def make_server(port: int = 0):
    """Create (but do not start) the HTTP server. Returns (server, key)."""
    key = secrets.token_urlsafe(24)
    state = _State()
    workers = threading.BoundedSemaphore(MAX_WORKERS)

    def set_state(**kw):
        with state.lock:
            for k, v in kw.items():
                setattr(state, k, v)

    def run_scan(root):
        def progress(stage, done, total):
            with state.lock:
                if state._cancel:
                    raise _Cancelled()
                state.stage = stage
                if stage == "walk":
                    state.files_seen = done
                    state.total = 0
                else:
                    state.files_seen = done
                    state.total = total
        try:
            result = core.scan(root, progress=progress)
        except _Cancelled:
            set_state(state="idle", stage="", files_seen=0, total=0,
                      result=None, error=None, _cancel=False, _busy=False)
            return
        except Exception as e:  # UnsafePathError included
            set_state(state="error", error=str(e), _busy=False)
            return
        holding, manual = core.discover_holding(root)
        with state.lock:
            state._scan = result
            state._scan_root = root
            state.result = result.summary()
            # Restart recovery: only offer a holding folder that fully
            # validates for THIS root (registry, journal, binding agree);
            # never carry one over from a previous folder.
            state.holding, state.manual_holding = holding, manual
            state.state = "error" if manual else "scanned"
            if manual:
                state.error = "Automatic recovery is unavailable for this holding folder. No files were moved."
            state._busy = False

    def run_sweep():
        with state.lock:
            scan_result = state._scan
            root = state._scan_root
        if scan_result is None or not scan_result.groups:
            set_state(state="error", error="Scan a folder first.", _busy=False)
            return

        def progress(stage, done, total):
            set_state(done=done, total=total)
        try:
            result = core.sweep(scan_result.groups, root, progress=progress)
        except Exception as e:
            holding = core.local_holding_path(root)
            set_state(state="error", error=str(e), holding=holding, _busy=False)
            return
        with state.lock:
            state.result = result
            state.holding = result["holding"]
            state.state = "swept"
            state._busy = False

    def run_undo():
        with state.lock:
            holding = state.holding
        if not holding:
            set_state(state="error", error="There is nothing to put back.",
                      _busy=False)
            return

        def progress(stage, done, total):
            set_state(done=done, total=total)
        try:
            result = core.undo(holding, progress=progress)
        except Exception as e:
            set_state(state="error", error=str(e), _busy=False)
            return
        with state.lock:
            state.result = result
            # Keep recovery available unless every recorded file came back.
            if result.get("complete"):
                state.holding = None
            state.state = "undone"
            state._busy = False

    class Handler(BaseHTTPRequestHandler):
        server_version = "DuplicateSweep/" + VERSION

        def setup(self):
            super().setup()
            try:
                self.connection.settimeout(15)
            except OSError:
                pass

        # -- helpers -------------------------------------------------
        def _ok(self, allow_query=False):
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return False
            given = self.headers.get(KEY_HEADER)
            if given is None and allow_query:
                from urllib.parse import urlparse, parse_qs
                given = parse_qs(urlparse(self.path).query).get("key", [None])[0]
            return _key_matches(given, key)

        def _send_json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self):
            if self.headers.get("Transfer-Encoding") is not None:
                return None
            lengths = self.headers.get_all("Content-Length") or []
            if len(lengths) > 1:
                return None
            try:
                n = int(lengths[0]) if lengths else 0
            except ValueError:
                return None
            if n > MAX_BODY or n < 0:
                return None
            if n == 0:
                return {}
            try:
                return json.loads(self.rfile.read(n))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return None

        def log_message(self, *args):
            pass

        # -- routes --------------------------------------------------
        def do_GET(self):
            from urllib.parse import urlparse
            path = urlparse(self.path).path
            if path == "/":
                # First page load: the key arrives in the link we opened.
                if not self._ok(allow_query=True):
                    self._send_json({"error": "This window belongs to another "
                                    "Duplicate Sweep session. Open the app again."}, 403)
                    return
                body = ui.PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)
                return
            if not self._ok():
                self._send_json({"error": "This window belongs to another "
                                "Duplicate Sweep session. Open the app again."}, 403)
                return
            if path == "/api/status":
                snap = state.snapshot()
                snap["shortcuts"] = _folder_shortcuts()
                snap["default_folder"] = snap["shortcuts"][0]["path"] if snap["shortcuts"] else ""
                self._send_json(snap)
            else:
                self._send_json({"error": "Not found."}, 404)

        def do_POST(self):
            if not self._ok():
                self._send_json({"error": "This window belongs to another "
                                "Duplicate Sweep session. Open the app again."}, 403)
                return
            from urllib.parse import urlparse
            path = urlparse(self.path).path
            body = self._read_body()
            if body is None:
                self._send_json({"error": "That request was not readable."}, 400)
                return
            try:
                if path == "/api/scan":
                    folder = body.get("folder")
                    if not isinstance(folder, str) or not folder.strip():
                        self._send_json({"error": "Type or paste a folder path first."}, 400)
                        return
                    root = core.check_root(folder)  # validate before we start
                    with state.lock:
                        if state._busy:
                            self._send_json({"error": "It is already working."}, 409)
                            return
                        # A new scan drops any pairing with a previous
                        # folder: recovery offers are bound to this root.
                        state.holding = None
                        state.manual_holding = False
                        state._scan = None
                        state._scan_root = root
                        state.generation = generation = secrets.token_urlsafe(24)
                        state._busy = True
                        state.state = "scanning"
                        state.stage = "walk"
                        state.files_seen = 0
                        state.total = 0
                        state.result = None
                        state.error = None
                        state._cancel = False
                    threading.Thread(target=run_scan, args=(root,), daemon=True).start()
                    self._send_json({"started": True, "generation": generation})
                elif path == "/api/cancel":
                    with state.lock:
                        if not _key_matches(body.get("generation"), state.generation):
                            self._send_json({"error": "This view is out of date."}, 409)
                            return
                        if state.state == "scanning":
                            state._cancel = True
                    self._send_json({"ok": True})
                elif path == "/api/sweep":
                    with state.lock:
                        if state._busy:
                            self._send_json({"error": "It is already working."}, 409)
                            return
                        if state.state not in ("scanned", "undone") or state._scan is None:
                            self._send_json({"error": "Scan a folder first."}, 400)
                            return
                        if not _key_matches(body.get("generation"), state.generation):
                            self._send_json({"error": "This view is out of date. Scan the intended folder again. No files were moved."}, 409)
                            return
                        state.generation = generation = secrets.token_urlsafe(24)
                        state._busy = True
                        state.state = "sweeping"
                        state.done = 0
                        state.total = 0
                    threading.Thread(target=run_sweep, daemon=True).start()
                    self._send_json({"started": True, "generation": generation})
                elif path == "/api/undo":
                    with state.lock:
                        if state._busy:
                            self._send_json({"error": "It is already working."}, 409)
                            return
                        if not state.holding or state.manual_holding:
                            self._send_json({"error": "There is nothing to put back."}, 400)
                            return
                        if not _key_matches(body.get("generation"), state.generation):
                            self._send_json({"error": "This view is out of date. Scan the intended folder again. No files were moved."}, 409)
                            return
                        state.generation = generation = secrets.token_urlsafe(24)
                        state._busy = True
                        state.state = "undoing"
                        state.done = 0
                        state.total = 0
                    threading.Thread(target=run_undo, daemon=True).start()
                    self._send_json({"started": True, "generation": generation})
                elif path == "/api/open":
                    with state.lock:
                        if not _key_matches(body.get("generation"), state.generation):
                            self._send_json({"error": "This view is out of date. Scan the intended folder again."}, 409)
                            return
                        holding = state.holding
                        root = state._scan_root
                        if not holding or not root or core.local_holding_path(root) != holding:
                            self._send_json({"error": "The holding folder is not there or is unsafe to open."}, 400)
                            return
                        _open_folder(holding)
                    self._send_json({"ok": True})
                else:
                    self._send_json({"error": "Not found."}, 404)
            except Exception as e:  # never leak a traceback to the page
                self._send_json({"error": str(e)}, 400)

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def process_request(self, request, client_address):
            # Bound concurrency BEFORE a thread is spawned, not after.
            if not workers.acquire(blocking=False):
                try:
                    request.sendall(
                        b"HTTP/1.1 503 Busy\r\nContent-Length: 4\r\n"
                        b"Connection: close\r\n\r\nbusy")
                except OSError:
                    pass
                try:
                    request.close()
                except OSError:
                    pass
                return
            try:
                super().process_request(request, client_address)
            except Exception:
                workers.release()
                raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                workers.release()

    server = Server(("127.0.0.1", port), Handler)
    return server, key


def _open_folder(path):
    if os.name == "nt":
        os.startfile(path)  # type: ignore[attr-defined]
    else:
        import subprocess
        opener = "open" if os.uname().sysname == "Darwin" else "xdg-open"
        try:
            subprocess.Popen([opener, path],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(
        prog="dupesweep",
        description="Duplicate Sweep: find exact duplicate files and tidy them "
                    "away safely. Duplicate Sweep itself never deletes.")
    parser.add_argument("--port", type=int, default=0,
                        help="Port for the local window (default: pick a free one)")
    parser.add_argument("--no-browser", action="store_true",
                        help="Do not open the browser window automatically")
    args = parser.parse_args(argv)

    server, key = make_server(args.port)
    url = "http://127.0.0.1:%d/?key=%s" % (server.server_address[1], key)
    print("Duplicate Sweep is running in your browser.", flush=True)
    print("If the window did not open, copy this address into your browser:", flush=True)
    print(url, flush=True)
    print("Close this window (or press Ctrl+C) to quit.", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
