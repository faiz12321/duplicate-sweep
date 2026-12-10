"""Smoke test: python tests/smoke_exe.py <path-to-exe-or-'python run.py'>"""
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

cmd = shlex.split(sys.argv[1], posix=(os.name != "nt"))
base = os.path.realpath(tempfile.mkdtemp(prefix="smoke", dir=os.environ.get("DUPE_SWEEP_TEST_TMP")))
os.environ.setdefault("DUPE_SWEEP_REGISTRY", os.path.join(base, "registry.json"))
proc = None
try:
    docs = os.path.join(base, "docs")
    os.makedirs(os.path.join(docs, "old"))
    a = os.path.join(docs, "report.pdf")
    b = os.path.join(docs, "old", "copy of report.pdf")
    content = b"duplicate-content" * 5000
    for p in (a, b):
        with open(p, "wb") as f:
            f.write(content)
    with open(os.path.join(docs, "notes.txt"), "wb") as f:
        f.write(b"unique")

    out = subprocess.run(cmd + ["scan", docs], capture_output=True, text=True, timeout=300)
    print(out.stdout, out.stderr)
    assert out.returncode == 0 and "Extra copies:        1" in out.stdout, "scan failed"

    out = subprocess.run(cmd + ["sweep", docs], capture_output=True, text=True, timeout=300)
    print(out.stdout, out.stderr)
    holding = os.path.join(docs, "Duplicate Sweep Holding")
    assert out.returncode == 0 and os.path.isdir(holding), "sweep failed"
    assert os.path.exists(a) != os.path.exists(b), "exactly one copy should remain"

    out = subprocess.run(cmd + ["undo", docs], capture_output=True, text=True, timeout=300)
    print(out.stdout, out.stderr)
    assert out.returncode == 0, "undo failed"
    for p in (a, b):
        assert os.path.exists(p), "not restored: " + p
        assert open(p, "rb").read() == content, "bytes changed: " + p

    proc = subprocess.Popen(cmd + ["ui", "--no-browser"], stdout=subprocess.PIPE, text=True)
    url = None
    end = time.time() + 60
    while time.time() < end:
        line = proc.stdout.readline()
        if line.strip().startswith("http://127.0.0.1:"):
            url = line.strip()
            break
    assert url, "ui did not print its link"
    html = urllib.request.urlopen(url, timeout=15).read().decode()
    assert "Duplicate Sweep" in html
    print("SMOKE OK")
finally:
    if proc:
        proc.kill()
    shutil.rmtree(base, ignore_errors=True)
