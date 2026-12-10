"""End-to-end tests for the Duplicate Sweep local server."""
import http.client as http_client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dupesweep import core, server  # noqa: E402


def write(path, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def make_dup_tree():
    """A small tree with two duplicate groups and one unique file."""
    root = tempfile.mkdtemp(prefix="ds_srv_", dir=os.environ.get("DUPE_SWEEP_TEST_TMP"))
    write(os.path.join(root, "docs", "report.pdf"), b"dup-content-A" * 100)
    write(os.path.join(root, "misc", "copy of report.pdf"), b"dup-content-A" * 100)
    write(os.path.join(root, "photo.jpg"), b"dup-content-B" * 50)
    write(os.path.join(root, "backup", "photo backup.jpg"), b"dup-content-B" * 50)
    write(os.path.join(root, "notes.txt"), b"unique-content")
    return root


def http(url, body=None, raw_body=None, key=None):
    headers = {}
    if key is not None:
        headers["X-Duplicate-Sweep-Key"] = key
    if raw_body is not None:
        req = urllib.request.Request(url, data=raw_body, headers=headers)
    elif body is not None:
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), headers=headers)
    else:
        req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            raw = res.read()
            ctype = res.headers.get("Content-Type", "")
            if "json" in ctype:
                return res.status, json.loads(raw or b"{}")
            return res.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            return e.code, json.loads(payload or b"{}")
        except json.JSONDecodeError:
            return e.code, {}


class ServerCase(unittest.TestCase):
    server = None  # subclasses set their own when isolation matters

    def start_server(self):
        self.httpd, self.key = server.make_server(0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="ds_srv_env_")
        self._old_reg = os.environ.get("DUPE_SWEEP_REGISTRY")
        os.environ["DUPE_SWEEP_REGISTRY"] = os.path.join(self._tmp, "registry.json")
        self.addCleanup(self._restore_env)
        self.start_server()

    def _restore_env(self):
        if self._old_reg is None:
            os.environ.pop("DUPE_SWEEP_REGISTRY", None)
        else:
            os.environ["DUPE_SWEEP_REGISTRY"] = self._old_reg
        shutil.rmtree(self._tmp, ignore_errors=True)

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def api(self, path, **kw):
        if path in ("/api/sweep", "/api/undo", "/api/open", "/api/cancel") and kw.get("body") == {}:
            _, status = self.api("/api/status")
            kw["body"] = {"generation": status["generation"]}
        return http(self.url(path), key=self.key, **kw)

    def wait_state(self, want, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            code, s = self.api("/api/status")
            self.assertEqual(code, 200)
            if s["state"] == want:
                return s
            if s["state"] == "error":
                self.fail("server went to error state: %s" % s["error"])
            time.sleep(0.05)
        self.fail("timed out waiting for state %s" % want)


class TestAuth(ServerCase):
    def test_page_requires_key(self):
        for bad in ("", "wrong-key"):
            url = "http://127.0.0.1:%d/?key=%s" % (self.port, bad)
            code, _ = http(url)
            self.assertEqual(code, 403)

    def test_status_requires_key(self):
        code, _ = http(self.url("/api/status"))
        self.assertEqual(code, 403)
        # a query-string key no longer works for API calls
        code, _ = http(self.url("/api/status?key=" + self.key))
        self.assertEqual(code, 403)

    def test_wrong_header_key_refused(self):
        code, _ = http(self.url("/api/status"), key="nope")
        self.assertEqual(code, 403)

    def test_non_ascii_key_refused_not_crashed(self):
        conn = http_client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/status",
                     headers={"X-Duplicate-Sweep-Key": "kéy-\xe9"})
        res = conn.getresponse()
        res.read()
        conn.close()
        self.assertEqual(res.status, 403)

    def test_page_with_key(self):
        code, html = http(self.url("/?key=" + self.key))
        self.assertEqual(code, 200)
        self.assertIn("Duplicate Sweep", html)

    def test_status_idle(self):
        code, s = self.api("/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(s["state"], "idle")
        self.assertIsInstance(s["shortcuts"], list)

    def test_oversized_body_refused(self):
        code, data = self.api("/api/scan", raw_body=b"x" * (server.MAX_BODY + 1))
        self.assertEqual(code, 400)
        self.assertIn("error", data)

    def test_transfer_encoding_refused(self):
        conn = http_client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/api/scan")
        conn.putheader("X-Duplicate-Sweep-Key", self.key)
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders(b"0\r\n\r\n")
        res = conn.getresponse()
        body = res.read()
        conn.close()
        self.assertEqual(res.status, 400)
        self.assertIn(b"error", body)

    def test_unknown_route(self):
        code, _ = self.api("/api/whatever", body={})
        self.assertEqual(code, 404)

    def test_sweep_and_undo_before_scan_refused(self):
        code, data = self.api("/api/sweep", body={})
        self.assertEqual(code, 400)
        self.assertIn("Scan a folder first", data["error"])
        code, data = self.api("/api/undo", body={})
        self.assertEqual(code, 400)


class TestFlow(ServerCase):
    def test_full_cycle(self):
        root = make_dup_tree()
        self.addCleanup(shutil.rmtree, root, True)

        # scan without a folder is a friendly error
        code, data = self.api("/api/scan", body={"folder": ""})
        self.assertEqual(code, 400)
        self.assertIn("folder path", data["error"])

        # scan a folder that does not exist
        code, data = self.api("/api/scan",
                              body={"folder": os.path.join(root, "nope")})
        self.assertEqual(code, 400)
        self.assertIn("does not exist", data["error"])

        # real scan
        code, data = self.api("/api/scan", body={"folder": root})
        self.assertEqual(code, 200)
        s = self.wait_state("scanned")
        r = s["result"]
        self.assertEqual(r["duplicate_groups"], 2)
        self.assertEqual(r["duplicate_files"], 2)

        # sweep
        code, data = self.api("/api/sweep", body={})
        self.assertEqual(code, 200)
        s = self.wait_state("swept")
        r = s["result"]
        self.assertEqual(r["moved"], 2)
        self.assertTrue(os.path.isdir(r["holding"]))
        # exactly one copy of group A remains in place
        a1 = os.path.join(root, "docs", "report.pdf")
        a2 = os.path.join(root, "misc", "copy of report.pdf")
        self.assertEqual(
            sum(os.path.exists(p) for p in (a1, a2)), 1)

        # undo
        code, data = self.api("/api/undo", body={})
        self.assertEqual(code, 200)
        s = self.wait_state("undone")
        r = s["result"]
        self.assertEqual(r["restored"] + r["restored_renamed"], 2)
        self.assertTrue(r["complete"])
        # every file back and byte-identical
        expect = {
            os.path.join(root, "docs", "report.pdf"): b"dup-content-A" * 100,
            os.path.join(root, "misc", "copy of report.pdf"): b"dup-content-A" * 100,
            os.path.join(root, "photo.jpg"): b"dup-content-B" * 50,
            os.path.join(root, "backup", "photo backup.jpg"): b"dup-content-B" * 50,
        }
        for p, content in expect.items():
            self.assertTrue(os.path.exists(p), p)
            with open(p, "rb") as f:
                self.assertEqual(f.read(), content)

    def test_cancel_scan(self):
        root = tempfile.mkdtemp(prefix="ds_srv_cancel_", dir=os.environ.get("DUPE_SWEEP_TEST_TMP"))
        self.addCleanup(shutil.rmtree, root, True)
        for i in range(4000):
            write(os.path.join(root, "d%d" % (i % 8), "f%04d.txt" % i),
                  b"cancel-test-%d" % i)
        code, data = self.api("/api/scan", body={"folder": root})
        self.assertEqual(code, 200)
        code, _ = self.api("/api/cancel", body={})
        self.assertEqual(code, 200)
        # lands on idle (cancelled) or scanned (finished first) - both safe
        deadline = time.time() + 30
        final = None
        while time.time() < deadline:
            _, s = self.api("/api/status")
            if s["state"] in ("idle", "scanned"):
                final = s["state"]
                break
            time.sleep(0.05)
        self.assertIn(final, ("idle", "scanned"))


class TestRecoveryPairing(ServerCase):
    def test_scan_of_second_folder_drops_first_folders_holding(self):
        # Reviewer repro: sweep folder 1, then scan folder 2; folder 2's
        # status must not still offer folder 1's holding folder.
        root1 = make_dup_tree()
        self.addCleanup(shutil.rmtree, root1, True)
        root2 = make_dup_tree()
        self.addCleanup(shutil.rmtree, root2, True)

        code, _ = self.api("/api/scan", body={"folder": root1})
        self.assertEqual(code, 200)
        self.wait_state("scanned")
        code, _ = self.api("/api/sweep", body={})
        self.assertEqual(code, 200)
        s = self.wait_state("swept")
        self.assertTrue(s["holding"])

        code, _ = self.api("/api/scan", body={"folder": root2})
        self.assertEqual(code, 200)
        s = self.wait_state("scanned")
        self.assertIsNone(s["holding"])
        code, data = self.api("/api/undo", body={})
        self.assertEqual(code, 400)


    def test_other_tab_stale_move_and_restore_are_rejected(self):
        from pathlib import Path
        first, second = make_dup_tree(), make_dup_tree()
        for root in (first, second):
            self.addCleanup(shutil.rmtree, root, True)
        self.api("/api/scan", body={"folder": first})
        first_scan = self.wait_state("scanned")
        self.api("/api/sweep", body={"generation": first_scan["generation"]})
        first_holding = self.wait_state("swept")
        self.api("/api/scan", body={"folder": second})
        second_scan = self.wait_state("scanned")
        self.assertEqual(second_scan["folder"], second)
        code, _ = self.api("/api/sweep", body={"generation": first_scan["generation"]})
        self.assertEqual(code, 409)
        self.assertFalse(Path(core.holding_path_for(second)).exists())
        self.api("/api/sweep", body={"generation": second_scan["generation"]})
        second_holding = self.wait_state("swept")
        code, _ = self.api("/api/undo", body={"generation": first_holding["generation"]})
        self.assertEqual(code, 409)
        for root in (first, second):
            self.assertEqual(len(list((Path(core.holding_path_for(root)) / core.PAYLOAD_DIR).iterdir())), 2)
        self.api("/api/undo", body={"generation": second_holding["generation"]})
        self.assertTrue(self.wait_state("undone")["result"]["complete"])


class TestRecoveryAcrossRestart(ServerCase):
    def test_invalid_header_only_exposes_manual_recovery(self):
        root = make_dup_tree()
        self.addCleanup(shutil.rmtree, root, True)
        core.sweep(core.scan(root).groups, root)
        holding = core.holding_path_for(core.check_root(root))
        manifest = os.path.join(holding, core.MANIFEST_NAME)
        write(manifest, b"Unreadable record\n")
        payload = os.path.join(holding, core.PAYLOAD_DIR)
        before = sorted(os.listdir(payload))
        self.assertEqual(self.api("/api/scan", body={"folder": root})[0], 200)
        s = self.wait_state("error")
        self.assertEqual(s["holding"], holding)
        self.assertTrue(s["manual_holding"])
        self.assertEqual(self.api("/api/undo", body={})[0], 400)
        with mock.patch.object(server, "_open_folder") as opener:
            self.assertEqual(self.api("/api/open", body={})[0], 200)
            opener.assert_called_once_with(holding)
        self.assertEqual(sorted(os.listdir(payload)), before)

    def test_holding_rediscovered_after_restart(self):
        root = make_dup_tree()
        self.addCleanup(shutil.rmtree, root, True)

        # First server: scan and sweep.
        code, _ = self.api("/api/scan", body={"folder": root})
        self.assertEqual(code, 200)
        self.wait_state("scanned")
        code, _ = self.api("/api/sweep", body={})
        self.assertEqual(code, 200)
        s = self.wait_state("swept")
        self.assertEqual(s["result"]["moved"], 2)

        # Simulate the app being closed and reopened: a brand new server
        # with no memory of the sweep.
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd, self.key = server.make_server(0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

        # It starts clean...
        code, s = self.api("/api/status")
        self.assertEqual(code, 200)
        self.assertIsNone(s["holding"])

        # ...and scanning the same folder offers recovery again.
        code, _ = self.api("/api/scan", body={"folder": root})
        self.assertEqual(code, 200)
        s = self.wait_state("scanned")
        self.assertTrue(s["holding"])

        # And the put-back really works from the fresh session.
        code, _ = self.api("/api/undo", body={})
        self.assertEqual(code, 200)
        s = self.wait_state("undone")
        self.assertEqual(s["result"]["restored"] + s["result"]["restored_renamed"], 2)
        self.assertTrue(s["result"]["complete"])


if __name__ == "__main__":
    unittest.main()
