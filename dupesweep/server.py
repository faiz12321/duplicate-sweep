"""Duplicate Sweep local web server.

Runs only on this computer (127.0.0.1), behind a per-session key, and shows
the one-screen app in the default browser. No account, no cloud, nothing
leaves the PC.

Hardening rules (same contract as our other apps):
- Binds to 127.0.0.1 only and refuses requests from any other address.
- Every request needs the per-session key, compared in constant time.
- Request bodies are capped at 64 KB; oversized ones are refused.
- The server only ever scans a folder the user typed, only sweeps the scan
  it just made, only undoes its own last holding folder, and only opens
  that same holding folder. It takes no other paths from the network.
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
VERSION = "1.0.0"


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
        self.holding = None
        self._cancel = False
        self._scan = None      # last core.ScanResult
        self._scan_root = None
        self._busy = False     # a background job is running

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
            }


def make_server(port: int = 0):
    """Create (but do not start) the HTTP server. Returns (server, key)."""
    key = secrets.token_urlsafe(24)
    state = _State()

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
        with state.lock:
            state._scan = result
            state._scan_root = root
            state.result = result.summary()
            state.state = "scanned"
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
            set_state(state="error", error=str(e), _busy=False)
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
            state.holding = None
            state.state = "undone"
            state._busy = False

    class Handler(BaseHTTPRequestHandler):
        server_version = "DuplicateSweep/" + VERSION

        # -- helpers -------------------------------------------------
        def _ok(self):
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return False
            from urllib.parse import urlparse, parse_qs
            params = parse_qs(urlparse(self.path).query)
            given = params.get("key", [""])[0]
            return hmac.compare_digest(given, key)

        def _send_json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self):
            length = self.headers.get("Content-Length")
            try:
                n = int(length) if length else 0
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
            if not self._ok():
                self._send_json({"error": "This window belongs to another "
                                "Duplicate Sweep session. Open the app again."}, 403)
                return
            from urllib.parse import urlparse
            path = urlparse(self.path).path
            if path == "/":
                body = ui.PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/status":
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
                        state._busy = True
                        state.state = "scanning"
                        state.stage = "walk"
                        state.files_seen = 0
                        state.total = 0
                        state.result = None
                        state.error = None
                        state._cancel = False
                    threading.Thread(target=run_scan, args=(root,), daemon=True).start()
                    self._send_json({"started": True})
                elif path == "/api/cancel":
                    with state.lock:
                        if state.state == "scanning":
                            state._cancel = True
                    self._send_json({"ok": True})
                elif path == "/api/sweep":
                    with state.lock:
                        if state._busy:
                            self._send_json({"error": "It is already working."}, 409)
                            return
                        if state.state != "scanned" or state._scan is None:
                            self._send_json({"error": "Scan a folder first."}, 400)
                            return
                        state._busy = True
                        state.state = "sweeping"
                        state.done = 0
                        state.total = 0
                    threading.Thread(target=run_sweep, daemon=True).start()
                    self._send_json({"started": True})
                elif path == "/api/undo":
                    with state.lock:
                        if state._busy:
                            self._send_json({"error": "It is already working."}, 409)
                            return
                        if not state.holding:
                            self._send_json({"error": "There is nothing to put back."}, 400)
                            return
                        state._busy = True
                        state.state = "undoing"
                        state.done = 0
                        state.total = 0
                    threading.Thread(target=run_undo, daemon=True).start()
                    self._send_json({"started": True})
                elif path == "/api/open":
                    with state.lock:
                        holding = state.holding
                    if not holding or not os.path.isdir(holding):
                        self._send_json({"error": "The holding folder is not there."}, 400)
                        return
                    _open_folder(holding)
                    self._send_json({"ok": True})
                else:
                    self._send_json({"error": "Not found."}, 404)
            except Exception as e:  # never leak a traceback to the page
                self._send_json({"error": str(e)}, 400)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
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
                    "away safely. Nothing is ever deleted.")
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
