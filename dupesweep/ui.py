"""The one-screen web page for Duplicate Sweep.

Served by the local server only (127.0.0.1). No external fonts, scripts or
network calls: everything is inline so the app works fully offline.
"""

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Duplicate Sweep</title>
<style>
  :root {
    --bg: #070d17;
    --panel: #0d1626;
    --line: #1c2c47;
    --ink: #e8f1ff;
    --dim: #8fa3c4;
    --accent: #2ee6a8;
    --accent-ink: #04281c;
    --amber: #ffb454;
    --bad: #ff6b7a;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--ink);
    font-family: "Segoe UI", system-ui, sans-serif;
    padding: 18px;
    min-height: 100vh;
    display: flex; align-items: flex-start; justify-content: center;
  }
  .app {
    width: 100%; max-width: 560px; margin-top: 4vh;
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: 18px;
    overflow: hidden;
  }
  .bar {
    display: flex; align-items: center; gap: 10px;
    padding: 14px 18px; border-bottom: 1px solid var(--line);
  }
  .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 12px var(--accent); }
  .name { font-weight: 700; letter-spacing: .4px; }
  .tag { margin-left: auto; color: var(--dim); font-size: 12px; }
  .body { padding: 26px 22px 30px; text-align: center; }
  h1 { font-size: 24px; line-height: 1.3; margin-bottom: 10px; }
  .plain { color: var(--dim); font-size: 15px; line-height: 1.55; margin-bottom: 22px; }
  .folder { display: flex; gap: 10px; margin-bottom: 14px; }
  .folder input {
    flex: 1; text-align: left; background: var(--bg);
    border: 1px solid var(--line); border-radius: 10px;
    padding: 13px 14px; color: var(--ink); font-size: 14px;
    min-width: 0;
  }
  .folder input:focus { outline: none; border-color: var(--accent); }
  .chips { display: flex; flex-wrap: wrap; gap: 8px; justify-content: center; margin-bottom: 18px; }
  .chip {
    background: var(--bg); color: var(--dim);
    border: 1px solid var(--line); border-radius: 999px;
    padding: 7px 14px; font-size: 13px; cursor: pointer;
  }
  .chip:hover { color: var(--accent); border-color: var(--accent); }
  .go {
    display: block; width: 100%;
    background: var(--accent); color: var(--accent-ink);
    border: 0; border-radius: 12px;
    padding: 16px; font-size: 17px; font-weight: 700;
    box-shadow: 0 0 24px rgba(46,230,168,.35);
    cursor: pointer;
  }
  .go:disabled { opacity: .5; cursor: default; box-shadow: none; }
  .ghost {
    display: block; width: 100%; margin-top: 12px;
    background: transparent; color: var(--dim);
    border: 1px solid var(--line); border-radius: 12px;
    padding: 13px; font-size: 14px; font-weight: 600;
    cursor: pointer;
  }
  .ghost:hover { color: var(--ink); }
  .radar { width: 190px; margin: 6px auto 18px; display: block; }
  .sweep-arm { transform-origin: 100px 100px; animation: spin 2.4s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .num { font-family: ui-monospace, "Cascadia Mono", Consolas, monospace; color: var(--accent); font-weight: 700; }
  .stat-row { display: flex; justify-content: center; gap: 26px; margin: 16px 0 22px; flex-wrap: wrap; }
  .stat { text-align: center; }
  .stat .v { font-family: ui-monospace, Consolas, monospace; font-size: 22px; color: var(--accent); font-weight: 700; }
  .stat .k { color: var(--dim); font-size: 12px; margin-top: 3px; }
  .ok { color: var(--accent); font-weight: 700; }
  .fine { color: var(--dim); font-size: 12.5px; margin-top: 16px; line-height: 1.5; }
  .err {
    color: var(--bad); font-size: 14px; margin: 14px 0 0; line-height: 1.5;
  }
  .ver { text-align: center; color: #43597e; font-size: 11px; padding-bottom: 12px; }
  .hidden { display: none; }
</style>
</head>
<body>
<div class="app">
  <div class="bar"><span class="dot"></span><span class="name">Duplicate Sweep</span><span class="tag">free - on this PC only</span></div>
  <div class="body">

    <!-- start -->
    <div id="v-start">
      <h1>Find extra copies of your files</h1>
      <p class="plain">Pick a folder. It checks every file inside and finds exact copies, even when the names are different.</p>
      <div class="folder">
        <input id="folder" type="text" placeholder="Type or paste a folder path" spellcheck="false">
      </div>
      <div class="chips" id="chips"></div>
      <button class="go" id="b-scan">Find duplicates</button>
      <p class="fine">Nothing is changed or deleted while looking.</p>
      <p class="err hidden" id="e-start"></p>
    </div>

    <!-- scanning -->
    <div id="v-scan" class="hidden">
      <svg class="radar" viewBox="0 0 200 200">
        <circle cx="100" cy="100" r="92" fill="none" stroke="#1c2c47" stroke-width="2"/>
        <circle cx="100" cy="100" r="62" fill="none" stroke="#1c2c47" stroke-width="2"/>
        <circle cx="100" cy="100" r="32" fill="none" stroke="#1c2c47" stroke-width="2"/>
        <g class="sweep-arm">
          <path d="M100 100 L100 8 A92 92 0 0 1 165 35 Z" fill="#2ee6a8" opacity=".28"/>
          <line x1="100" y1="100" x2="100" y2="8" stroke="#2ee6a8" stroke-width="2.5"/>
        </g>
        <circle cx="137" cy="62" r="4" fill="#2ee6a8"/>
        <circle cx="66" cy="120" r="4" fill="#2ee6a8"/>
        <circle cx="118" cy="142" r="4" fill="#ffb454"/>
      </svg>
      <h1>Sweeping your folder...</h1>
      <p class="plain" id="scan-stage">Looking at <span class="num" id="scan-count">0</span> files so far. Big folders are fine, you can leave it running.</p>
      <button class="ghost" id="b-stop">Stop the scan</button>
    </div>

    <!-- result -->
    <div id="v-result" class="hidden">
      <h1 id="r-head">Found <span class="num" id="r-dups">0</span> extra copies</h1>
      <p class="plain" id="r-sub"></p>
      <div class="stat-row">
        <div class="stat"><div class="v" id="r-files">0</div><div class="k">files checked</div></div>
        <div class="stat"><div class="v" id="r-groups">0</div><div class="k">groups of copies</div></div>
        <div class="stat"><div class="v" id="r-wasted">0</div><div class="k">to free up</div></div>
      </div>
      <button class="go" id="b-clean">Clean safely</button>
      <button class="ghost hidden" id="b-again">Scan another folder</button>
      <p class="fine" id="r-fine">Extra copies move to a folder called "Duplicate Sweep Holding" - nothing is deleted. Put everything back anytime with one tap.</p>
    </div>

    <!-- working (sweep / undo) -->
    <div id="v-work" class="hidden">
      <svg class="radar" viewBox="0 0 200 200">
        <circle cx="100" cy="100" r="92" fill="none" stroke="#1c2c47" stroke-width="2"/>
        <circle cx="100" cy="100" r="62" fill="none" stroke="#1c2c47" stroke-width="2"/>
        <circle cx="100" cy="100" r="32" fill="none" stroke="#1c2c47" stroke-width="2"/>
        <g class="sweep-arm">
          <path d="M100 100 L100 8 A92 92 0 0 1 165 35 Z" fill="#2ee6a8" opacity=".28"/>
          <line x1="100" y1="100" x2="100" y2="8" stroke="#2ee6a8" stroke-width="2.5"/>
        </g>
      </svg>
      <h1 id="w-head">Moving extra copies...</h1>
      <p class="plain" id="w-sub"></p>
    </div>

    <!-- done -->
    <div id="v-done" class="hidden">
      <h1><span class="ok">Done.</span> <span class="num" id="d-gb">0</span> tidied away</h1>
      <p class="plain" id="d-sub"></p>
      <button class="go" id="b-open">Open the holding folder</button>
      <button class="ghost" id="b-undo">Put everything back</button>
      <p class="fine">Happy with it? You can delete the holding folder yourself whenever you're ready.</p>
    </div>

    <!-- undone -->
    <div id="v-undone" class="hidden">
      <h1><span class="ok">Everything is back.</span></h1>
      <p class="plain" id="u-sub"></p>
      <button class="go" id="b-home">Back to the start</button>
    </div>

    <!-- error -->
    <div id="v-error" class="hidden">
      <h1>Something stopped it</h1>
      <p class="plain" id="x-msg"></p>
      <button class="go" id="b-xhome">Back to the start</button>
    </div>

  </div>
  <div class="ver">v1.0.0</div>
</div>

<script>
const KEY = new URLSearchParams(location.search).get("key") || "";
const VIEWS = ["v-start","v-scan","v-result","v-work","v-done","v-undone","v-error"];
let poller = null;

function show(id) {
  for (const v of VIEWS) document.getElementById(v).classList.add("hidden");
  document.getElementById(id).classList.remove("hidden");
}
function fmt(n) { return n.toLocaleString("en-US"); }
function fmtBytes(n) {
  if (n < 1024) return n + " B";
  const units = ["KB","MB","GB","TB"];
  let v = n / 1024, i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return v.toFixed(1) + " " + units[i];
}
async function api(path, body) {
  const res = await fetch(path + (path.includes("?") ? "&" : "?") + "key=" + encodeURIComponent(KEY), {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body || {})
  });
  const data = await res.json();
  if (!res.ok || data.error) throw new Error(data.error || ("Error " + res.status));
  return data;
}
async function status() {
  const res = await fetch("/api/status?key=" + encodeURIComponent(KEY));
  return res.json();
}
function fail(msg) {
  stopPolling();
  document.getElementById("x-msg").textContent = msg;
  show("v-error");
}
function stopPolling() { if (poller) { clearInterval(poller); poller = null; } }

function pollScan() {
  stopPolling();
  poller = setInterval(async () => {
    try {
      const s = await status();
      if (s.state === "scanning") {
        const el = document.getElementById("scan-count");
        const st = document.getElementById("scan-stage");
        el.textContent = fmt(s.files_seen);
        if (s.stage === "quick") st.innerHTML = 'Checking likely copies: <span class="num">' + fmt(s.files_seen) + '</span> of ' + fmt(s.total) + '.';
        else if (s.stage === "full") st.innerHTML = 'Reading every byte of possible copies: <span class="num">' + fmt(s.files_seen) + '</span> of ' + fmt(s.total) + '. Big folders are fine, you can leave it running.';
      } else if (s.state === "scanned") {
        stopPolling();
        renderResult(s.result);
      } else if (s.state === "error") {
        fail(s.error || "The scan stopped.");
      } else if (s.state === "idle") {
        stopPolling();
        show("v-start");
      }
    } catch (e) { /* keep polling through a hiccup */ }
  }, 400);
}
function pollWork(kind) {
  stopPolling();
  poller = setInterval(async () => {
    try {
      const s = await status();
      if (s.state === "sweeping" || s.state === "undoing") {
        document.getElementById("w-sub").innerHTML =
          (s.state === "sweeping" ? "Moved " : "Put back ") +
          '<span class="num">' + fmt(s.done) + "</span> of " + fmt(s.total) + ".";
      } else if (s.state === "swept") {
        stopPolling();
        renderDone(s.result);
      } else if (s.state === "undone") {
        stopPolling();
        renderUndone(s.result);
      } else if (s.state === "error") {
        fail(s.error || "It stopped.");
      }
    } catch (e) { }
  }, 500);
}
function renderResult(r) {
  document.getElementById("r-files").textContent = fmt(r.files_scanned);
  document.getElementById("r-groups").textContent = fmt(r.duplicate_groups);
  document.getElementById("r-dups").textContent = fmt(r.duplicate_files);
  document.getElementById("r-wasted").textContent = fmtBytes(r.wasted_bytes);
  const clean = document.getElementById("b-clean");
  if (r.duplicate_files === 0) {
    document.getElementById("r-head").innerHTML = '<span class="ok">No extra copies here.</span>';
    document.getElementById("r-sub").textContent = "Every file in this folder is the only one of its kind. Nothing to do.";
    clean.classList.add("hidden");
    document.getElementById("b-again").classList.remove("hidden");
    document.getElementById("r-fine").textContent = "";
  } else {
    document.getElementById("r-head").innerHTML = 'Found <span class="num">' + fmt(r.duplicate_files) + "</span> extra copies";
    document.getElementById("r-sub").innerHTML = fmt(r.duplicate_groups) + " groups of identical files, taking <span class='num'>" + fmtBytes(r.wasted_bytes) + "</span>.<br>One copy of every file always stays where it is.";
    clean.classList.remove("hidden");
    document.getElementById("b-again").classList.add("hidden");
    document.getElementById("r-fine").textContent = 'Extra copies move to a folder called "Duplicate Sweep Holding" - nothing is deleted. Put everything back anytime with one tap.';
  }
  show("v-result");
}
function renderDone(r) {
  document.getElementById("d-gb").textContent = fmtBytes(r.moved_bytes);
  let sub = fmt(r.moved) + ' extra copies are in "Duplicate Sweep Holding" inside your folder. Nothing was deleted.';
  if (r.skipped_changed > 0) sub += " " + fmt(r.skipped_changed) + (r.skipped_changed === 1 ? " file had" : " files had") + " changed since the scan and " + (r.skipped_changed === 1 ? "was" : "were") + " left alone.";
  if (r.failed > 0) sub += " " + fmt(r.failed) + (r.failed === 1 ? " file" : " files") + " could not be moved and " + (r.failed === 1 ? "was" : "were") + " left alone.";
  document.getElementById("d-sub").textContent = sub;
  show("v-done");
}
function renderUndone(r) {
  let sub = fmt(r.restored + r.restored_renamed) + " files are back where they came from.";
  if (r.restored_renamed > 0) sub += " " + fmt(r.restored_renamed) + " came back with a new name because something else had taken the old spot - nothing was overwritten.";
  if (r.missing > 0) sub += " " + fmt(r.missing) + (r.missing === 1 ? " recorded file was" : " recorded files were") + " no longer in the holding folder.";
  if (r.kept_unrecorded > 0) sub += " " + fmt(r.kept_unrecorded) + (r.kept_unrecorded === 1 ? " file you put" : " files you put") + " in the holding folder yourself " + (r.kept_unrecorded === 1 ? "was" : "were") + " left there.";
  document.getElementById("u-sub").textContent = sub;
  show("v-undone");
}

document.getElementById("b-scan").addEventListener("click", async () => {
  const folder = document.getElementById("folder").value.trim();
  const err = document.getElementById("e-start");
  err.classList.add("hidden");
  if (!folder) { err.textContent = "Type or paste a folder path first."; err.classList.remove("hidden"); return; }
  try {
    await api("/api/scan", {folder: folder});
    document.getElementById("scan-count").textContent = "0";
    show("v-scan");
    pollScan();
  } catch (e) { err.textContent = e.message; err.classList.remove("hidden"); }
});
document.getElementById("b-stop").addEventListener("click", async () => {
  try { await api("/api/cancel"); } catch (e) { }
});
document.getElementById("b-clean").addEventListener("click", async () => {
  try {
    await api("/api/sweep");
    document.getElementById("w-head").textContent = "Moving extra copies...";
    document.getElementById("w-sub").textContent = "Starting...";
    show("v-work");
    pollWork();
  } catch (e) { fail(e.message); }
});
document.getElementById("b-undo").addEventListener("click", async () => {
  try {
    await api("/api/undo", {});
    document.getElementById("w-head").textContent = "Putting everything back...";
    document.getElementById("w-sub").textContent = "Starting...";
    show("v-work");
    pollWork();
  } catch (e) { fail(e.message); }
});
document.getElementById("b-open").addEventListener("click", async () => {
  try { await api("/api/open", {}); } catch (e) { }
});
document.getElementById("b-home").addEventListener("click", () => show("v-start"));
document.getElementById("b-xhome").addEventListener("click", () => show("v-start"));
document.getElementById("b-again").addEventListener("click", () => show("v-start"));

(async function init() {
  try {
    const s = await status();
    const chips = document.getElementById("chips");
    for (const c of s.shortcuts) {
      const b = document.createElement("button");
      b.className = "chip";
      b.textContent = c.label;
      b.addEventListener("click", () => { document.getElementById("folder").value = c.path; });
      chips.appendChild(b);
    }
    if (s.default_folder) document.getElementById("folder").value = s.default_folder;
    if (s.state === "scanning") { show("v-scan"); pollScan(); }
    else if (s.state === "scanned") renderResult(s.result);
    else if (s.state === "swept") renderDone(s.result);
  } catch (e) { }
})();
</script>
</body>
</html>
"""
