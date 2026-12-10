"""Duplicate Sweep's one-screen app (served by server.py).

Radar theme. Emerald sonar over a deep sea grid: scan sweeps the room for
echoes, sweep moves the clutter into a holding dock, undo brings it back.
"""

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Duplicate Sweep</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><circle cx='50' cy='50' r='40' fill='none' stroke='%2334d399' stroke-width='9'/><line x1='50' y1='50' x2='82' y2='26' stroke='%2334d399' stroke-width='9' stroke-linecap='round'/></svg>">
<style>
:root{
  --bg:#04070d;
  --card:#08111a;
  --line:#14283a;
  --ink:#e6f4ee;
  --dim:#8fb2a6;
  --emer:#34d399;
  --emer-soft:rgba(52,211,153,.14);
  --amber:#fbbf24;
  --red:#f87171;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%}
body{
  font-family:ui-sans-serif,system-ui,"Segoe UI",Roboto,Arial,sans-serif;
  background:radial-gradient(1200px 700px at 70% -10%, #0a1a26 0%, var(--bg) 55%) fixed;
  color:var(--ink);
  min-height:100vh;
  display:flex;align-items:center;justify-content:center;
  padding:24px;
}
.app{width:min(860px,100%)}
.brand{display:flex;align-items:center;gap:14px;margin-bottom:18px}
.brand h1{font-size:clamp(26px,4.5vw,36px);letter-spacing:.02em;font-weight:750}
.brand .tag{color:var(--dim);font-size:14px;margin-top:2px}
.radar{width:52px;height:52px;flex:0 0 auto}
.card{
  background:linear-gradient(180deg, rgba(20,40,58,.55), rgba(8,17,26,.9));
  border:1px solid var(--line);
  border-radius:18px;
  padding:clamp(18px,3.5vw,30px);
  box-shadow:0 24px 60px rgba(0,0,0,.45);
  backdrop-filter:blur(3px);
}
.view{display:none}
.view.on{display:block;animation:fade .35s ease}
@keyframes fade{from{opacity:0;transform:translateY(6px)}to{opacity:1}}
h2{font-size:clamp(19px,3vw,24px);margin-bottom:8px}
p.lead{color:var(--dim);font-size:15px;line-height:1.55;margin-bottom:16px}
.field{display:flex;gap:10px;margin-bottom:12px;flex-wrap:wrap}
input[type=text]{
  flex:1;min-width:220px;
  background:#050c13;border:1px solid var(--line);border-radius:12px;
  color:var(--ink);font-size:15px;padding:13px 16px;outline:none;
}
input[type=text]:focus{border-color:var(--emer)}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:18px}
.chip{
  border:1px solid var(--line);background:transparent;color:var(--dim);
  font-size:13px;padding:7px 13px;border-radius:999px;cursor:pointer;
}
.chip:hover,.chip.sel{border-color:var(--emer);color:var(--emer)}
.btn{
  font:inherit;font-weight:650;font-size:15px;border:0;border-radius:12px;
  padding:13px 22px;cursor:pointer;
}
.btn-primary{background:var(--emer);color:#04231a}
.btn-primary:hover{background:#4be3ab}
.btn-ghost{background:transparent;border:1px solid var(--line);color:var(--dim)}
.btn-ghost:hover{color:var(--ink);border-color:var(--dim)}
.btn[disabled]{opacity:.5;cursor:default}
.row{display:flex;gap:10px;flex-wrap:wrap}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin:18px 0}
.stat{
  background:#050c13;border:1px solid var(--line);border-radius:14px;
  padding:14px 16px;text-align:center;
}
.stat .n{font-size:clamp(22px,4vw,30px);font-weight:750}
.stat .l{color:var(--dim);font-size:12.5px;margin-top:3px;letter-spacing:.03em;text-transform:uppercase}
.stat .n.em{color:var(--emer)}
.note{color:var(--dim);font-size:13.5px;line-height:1.55;margin-top:6px}
.note b{color:var(--ink);font-weight:650}
.scope{
  border:1px dashed var(--line);border-radius:12px;color:var(--dim);
  font-size:13px;padding:10px 14px;margin-top:16px;line-height:1.5;
}
.scope b{color:var(--emer)}
.stage{color:var(--dim);font-size:14px;margin:14px 0 6px;min-height:20px}
[hidden]{display:none !important}
.track{height:10px;background:#050c13;border:1px solid var(--line);border-radius:99px;overflow:hidden;margin-bottom:14px}
.fill{height:100%;width:0%;background:linear-gradient(90deg,#0e5c43,var(--emer));transition:width .3s}
.sweepfx{position:relative;height:180px;border:1px solid var(--line);border-radius:14px;background:#050c13;overflow:hidden;margin-top:6px}
.sweepfx .grid{position:absolute;inset:0;background:
  repeating-linear-gradient(0deg,transparent 0 19px,rgba(52,211,153,.06) 19px 20px),
  repeating-linear-gradient(90deg,transparent 0 19px,rgba(52,211,153,.06) 19px 20px);}
.sweepfx .beam{position:absolute;inset:-50%;background:conic-gradient(from 0deg, rgba(52,211,153,.35), transparent 18%);animation:spin 1.6s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.sweepfx .pct{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:30px;font-weight:750}
.err{border:1px solid #4c1d1d;background:#1a0c0c;color:#fca5a5;border-radius:12px;padding:14px 16px;font-size:14.5px;margin-top:16px;line-height:1.5;word-break:break-word}
.okword{color:var(--emer);font-weight:700}
.warn{color:var(--amber)}
.foot{color:var(--dim);font-size:12.5px;text-align:center;margin-top:14px}
.foot a{color:var(--dim)}
.small{font-size:13px;color:var(--dim)}
@media (max-width:560px){
  body{padding:12px}
  .btn{padding:12px 16px}
  .sweepfx{height:140px}
}
</style>
</head>
<body>
<div class="app">
  <div class="brand">
    <svg class="radar" viewBox="0 0 100 100">
      <circle cx="50" cy="50" r="44" fill="none" stroke="#14283a" stroke-width="4"/>
      <circle cx="50" cy="50" r="30" fill="none" stroke="#14283a" stroke-width="3"/>
      <circle cx="50" cy="50" r="15" fill="none" stroke="#14283a" stroke-width="2"/>
      <line x1="50" y1="50" x2="86" y2="22" stroke="#34d399" stroke-width="5" stroke-linecap="round"/>
      <circle cx="50" cy="50" r="5" fill="#34d399"/>
      <circle cx="66" cy="38" r="3.4" fill="#34d399"/>
      <circle cx="33" cy="61" r="3.4" fill="#34d399"/>
    </svg>
    <div>
      <h1>Duplicate Sweep</h1>
      <div class="tag">Exact duplicates, tidied away safely. Duplicate Sweep itself never deletes.</div>
    </div>
  </div>

  <div class="card">

    <!-- Pick a folder -->
    <section id="v-pick" class="view on">
      <h2>Which folder should it check?</h2>
      <p class="lead">Pick a folder on this PC. It finds exact duplicates inside, keeps one copy of
        each, and tucks the extras into a <b>&ldquo;Duplicate Sweep holding&rdquo;</b> folder inside it. If the recovery record is intact, you can put the copies back.</p>
      <div class="field">
        <input id="folder" type="text" placeholder="Type or paste a folder path&hellip;" spellcheck="false">
      </div>
      <div class="chips" id="chips"></div>
      <div class="row">
        <button class="btn btn-primary" id="b-scan">Scan this folder</button>
      </div>
      <div class="err" id="e-pick" style="display:none"></div>
      <div class="scope">It works on <b>this PC only</b>: not inside Windows or Program Files, not on
        network drives, not a whole drive&rsquo;s root, and not cloud-only &ldquo;online files&rdquo; you
        have not downloaded. It skips links and shortcuts and never follows them.</div>
    </section>

    <!-- Working -->
    <section id="v-work" class="view">
      <h2 id="w-title">Scanning&hellip;</h2>
      <div class="stage" id="w-stage">Opening the folder&hellip;</div>
      <div class="track"><div class="fill" id="w-fill"></div></div>
      <div class="sweepfx"><div class="grid"></div><div class="beam"></div><div class="pct" id="w-pct"></div></div>
      <div class="row" style="margin-top:14px">
        <button class="btn btn-ghost" id="b-cancel">Stop</button>
      </div>
    </section>

    <!-- Results after scan -->
    <section id="v-result" class="view">
      <h2 id="r-title">Scan complete</h2>
      <p class="note" id="r-folder" style="overflow-wrap:anywhere"></p>
      <div id="r-none" style="display:none">
        <p class="lead okword">No exact duplicates found. That folder is already tidy.</p>
        <div class="row">
          <button class="btn btn-primary" id="b-again1">Check another folder</button>
          <button class="btn btn-ghost" id="b-undo1" style="display:none">Put everything back</button>
        </div>
      </div>
      <div id="r-some" style="display:none">
        <div class="stats">
          <div class="stat"><div class="n" id="s-files">0</div><div class="l">files checked</div></div>
          <div class="stat"><div class="n" id="s-groups">0</div><div class="l">duplicate groups</div></div>
          <div class="stat"><div class="n em" id="s-copies">0</div><div class="l">copies to move</div></div>
          <div class="stat"><div class="n em" id="s-space">0</div><div class="l">space to tidy</div></div>
        </div>
        <p class="note" id="r-skipped"></p>
        <p class="note">It aims to keep <b>one copy of each file where it is</b> (the one with the shortest path) and moves the extra copies into <b>Duplicate Sweep holding</b> inside the folder you checked. Keep the recovery record with the held copies.</p>
        <p class="note">Back up important files before moving them. A holding folder is not a backup.</p>
        <div class="row">
          <button class="btn btn-primary" id="b-sweep">Move the extra copies</button>
          <button class="btn btn-ghost" id="b-back1">Back</button>
          <button class="btn btn-ghost" id="b-undo2" style="display:none">Put everything back</button>
        </div>
      </div>
    </section>

    <!-- Done -->
    <section id="v-done" class="view">
      <h2 id="d-title">All tidy</h2>
      <p class="note" id="d-folder" style="overflow-wrap:anywhere"></p>
      <div class="stats">
        <div class="stat"><div class="n em" id="d-moved">0</div><div class="l">copies moved</div></div>
        <div class="stat"><div class="n em" id="d-space">0</div><div class="l">tidied in holding</div></div>
      </div>
      <p class="note" id="d-note">Your files are in <b>Duplicate Sweep holding</b>, inside the folder you checked. Check the files that stayed and keep the recovery record with the held copies. To undo the move, use Put everything back.</p>
      <p class="note warn" id="d-skipped" style="display:none"></p>
      <div class="row">
        <button class="btn btn-ghost" id="b-open">Show me the holding folder</button>
        <button class="btn btn-ghost" id="b-undo3">Put everything back</button>
        <button class="btn btn-primary" id="b-again2">Check another folder</button>
      </div>
    </section>

    <!-- Restored -->
    <section id="v-undone" class="view">
      <h2 id="u-title">Everything is back</h2>
      <p class="note" id="u-folder" style="overflow-wrap:anywhere"></p>
      <p class="lead" id="u-msg">Every moved copy is back where it came from.</p>
      <div class="row">
        <button class="btn btn-primary" id="b-again3">Check another folder</button>
        <button class="btn btn-ghost" id="b-undo4" style="display:none">Put everything back</button>
      </div>
    </section>

    <!-- Oops -->
    <section id="v-error" class="view">
      <h2>Something needs attention</h2>
      <div class="err" id="e-msg"></div>
      <p class="note" id="e-recovery" style="overflow-wrap:anywhere"></p>
      <div class="row" style="margin-top:16px">
        <button class="btn btn-primary" id="b-retry">Back to the start</button>
        <button class="btn btn-ghost" id="b-open-error" hidden>Show me the holding folder</button>
      </div>
    </section>

  </div>
  <div class="foot">Runs only on this PC &middot; no account &middot; nothing leaves your computer</div>
</div>

<script>
const $ = id => document.getElementById(id);
const VIEWS = ["v-pick","v-work","v-result","v-done","v-undone","v-error"];

// The session key arrives in the link we opened. Move it to sessionStorage
// (per-tab, gone when the tab closes) so it does not linger in browser
// history but a refresh of this tab still works; send it in a header.
let KEY = new URLSearchParams(location.search).get("key") || "";
try {
  if (KEY) sessionStorage.setItem("ds-key", KEY);
  else KEY = sessionStorage.getItem("ds-key") || "";
} catch (e) {}
history.replaceState(null, "", location.pathname);

function show(id){ VIEWS.forEach(v => $(v).classList.toggle("on", v === id)); }
function fmtBytes(n){
  if(n < 1024) return n + " B";
  const u = ["KB","MB","GB","TB"]; let i = -1;
  do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
  return n.toFixed(n >= 10 ? 0 : 1) + " " + u[i];
}
function fmtCount(n){ return n.toLocaleString("en-US"); }

async function api(path, body){
  const r = await fetch(path, {
    method: "POST",
    headers: {"Content-Type":"application/json", "X-Duplicate-Sweep-Key": KEY},
    body: JSON.stringify(body || {})
  });
  const j = await r.json().catch(() => ({error:"No answer from Duplicate Sweep."}));
  if (!r.ok) throw new Error(j.error || "Something went wrong.");
  return j;
}
async function status(){
  const r = await fetch("/api/status", {headers: {"X-Duplicate-Sweep-Key": KEY}});
  return r.ok ? r.json() : null;
}

let chips = [];
function renderChips(def){
  const box = $("chips");
  box.innerHTML = "";
  chips.forEach(c => {
    const b = document.createElement("button");
    b.className = "chip" + ($("folder").value === c.path ? " sel" : "");
    b.textContent = c.label;
    b.onclick = () => { $("folder").value = c.path; renderChips(); };
    box.appendChild(b);
  });
  if (def && !$("folder").value) $("folder").value = def;
}

let displayed = null;
function bindView(s, folderLine){
  displayed = s;
  $(folderLine).textContent = s.folder ? "Folder: " + s.folder : "";
}
function showError(message, recovery){
  $("e-msg").textContent = message;
  displayed = recovery || null;
  $("b-open-error").hidden = !recovery?.holding;
  $("e-recovery").textContent = recovery?.holding ? "Holding folder: " + recovery.holding + ". Keep the folder and its recovery record. For manual recovery, match each payload ID to its original path in the record and copy the file back without replacing existing files. If the record is unreadable, keep the folder intact and recover from a backup or get help." : "";
  show("v-error");
}
function renderResult(s){
  bindView(s, "r-folder");
  const r = s.result;
  $("s-files").textContent = fmtCount(r.files_scanned);
  $("s-groups").textContent = fmtCount(r.duplicate_groups);
  $("s-copies").textContent = fmtCount(r.duplicate_files);
  $("s-space").textContent = fmtBytes(r.wasted_bytes);
  const skipBits = [];
  if (r.unreadable) skipBits.push(fmtCount(r.unreadable) + " unreadable skipped");
  if (r.offline) skipBits.push(fmtCount(r.offline) + " cloud-only skipped");
  $("r-skipped").textContent = skipBits.length ? "Not counted: " + skipBits.join(" \u00b7 ") + "." : "";
  $("r-none").style.display = r.duplicate_groups ? "none" : "block";
  $("r-some").style.display = r.duplicate_groups ? "block" : "none";
  $("b-undo1").style.display = s.holding ? "inline-block" : "none";
  $("b-undo2").style.display = s.holding ? "inline-block" : "none";
  $("r-title").textContent = r.duplicate_groups ? "It found duplicates to tidy" : "Scan complete";
  show("v-result");
}

function renderDone(s){
  bindView(s, "d-folder");
  const r = s.result;
  $("d-moved").textContent = fmtCount(r.moved || 0);
  $("d-space").textContent = fmtBytes(r.moved_bytes || 0);
  const bits = [];
  if (r.groups_skipped_winner) bits.push(fmtCount(r.groups_skipped_winner) + " group(s) left in place because the kept copy changed or vanished");
  if (r.groups_skipped_changed) bits.push(fmtCount(r.groups_skipped_changed) + " group(s) left in place because a copy changed since the scan");
  if (r.failed) bits.push(fmtCount(r.failed) + " could not be moved");
  if (bits.length){
    $("d-skipped").textContent = "Heads up: " + bits.join(" \u00b7 ") + ".";
    $("d-skipped").style.display = "block";
  } else {
    $("d-skipped").style.display = "none";
  }
  show("v-done");
}

function renderUndone(s){
  bindView(s, "u-folder");
  const r = s.result || {};
  const complete = !!r.complete;
  if (complete){
    $("u-title").textContent = "Restore complete";
    $("u-msg").textContent = r.restored_renamed
      ? fmtCount(r.restored_renamed) + " restored with new names because the original names were taken."
      : "No recorded copies are waiting to be restored.";
  } else {
    $("u-title").textContent = "Partly put back";
    const parts = [];
    parts.push(fmtCount(r.restored || 0) + " restored");
    if (r.restored_renamed) parts.push(fmtCount(r.restored_renamed) + " restored with new names (the old spot was taken)");
    if (r.missing) parts.push(fmtCount(r.missing) + " no longer in holding");
    if (r.kept_foreign) parts.push(fmtCount(r.kept_foreign) + " changed file(s) kept safe in holding");
    if (r.kept_unrecorded_payloads) parts.push(fmtCount(r.kept_unrecorded_payloads) + " unmatched held entries left in place");
    if (r.failed) parts.push(fmtCount(r.failed) + " failed");
    $("u-msg").textContent = parts.join(" \u00b7 ") +
      ". Keep the holding folder and its recovery record. You can try again after fixing any issue.";
  }
  $("b-undo4").style.display = s.holding ? "inline-block" : "none";
  show("v-undone");
}

let poll = null, watch = null;
function startPoll(generation){
  stopPoll();
  const session = {generation, reading: false};
  watch = session;
  poll = setInterval(() => tick(session), 400);
  tick(session);
}
function stopPoll(){
  if (poll) clearInterval(poll);
  poll = null;
  watch = null;
}

async function tick(session){
  if (watch !== session || session.reading) return;
  session.reading = true;
  let s;
  try { s = await status(); } catch(e){ return; }
  finally { session.reading = false; }
  if (watch !== session || !s) return;
  if (s.generation !== session.generation){
    stopPoll();
    showError("Another window changed the selected folder. Scan the folder you intended again.");
    return;
  }
  switch (s.state){
    case "scanning":
      show("v-work");
      $("w-title").textContent = "Scanning\u2026";
      $("b-cancel").style.display = "inline-block";
      if (s.stage === "walk"){
        $("w-stage").textContent = "Looking through the folder\u2026 " + fmtCount(s.files_seen) + " files so far";
        $("w-pct").textContent = "";
        $("w-fill").style.width = "8%";
      } else {
        const pct = s.total ? Math.round(100 * s.files_seen / s.total) : 0;
        $("w-stage").textContent = "Comparing contents\u2026 " + fmtCount(s.files_seen) + " of " + fmtCount(s.total) + " possible duplicates";
        $("w-pct").textContent = pct + "%";
        $("w-fill").style.width = pct + "%";
      }
      break;
    case "idle": again(); break;
    case "scanned": stopPoll(); renderResult(s); break;
    case "sweeping":
      show("v-work");
      $("w-title").textContent = "Tidying copies into holding\u2026";
      $("b-cancel").style.display = "none";
      {
        const pct = s.total ? Math.round(100 * s.done / s.total) : 0;
        $("w-stage").textContent = fmtCount(s.done) + " of " + fmtCount(s.total) + " groups";
        $("w-pct").textContent = pct + "%";
        $("w-fill").style.width = pct + "%";
      }
      break;
    case "swept": stopPoll(); renderDone(s); break;
    case "undoing":
      show("v-work");
      $("w-title").textContent = "Putting everything back\u2026";
      $("b-cancel").style.display = "none";
      {
        const pct = s.total ? Math.round(100 * s.done / s.total) : 0;
        $("w-stage").textContent = fmtCount(s.done) + " of " + fmtCount(s.total) + " copies";
        $("w-pct").textContent = pct + "%";
        $("w-fill").style.width = pct + "%";
      }
      break;
    case "undone": stopPoll(); renderUndone(s); break;
    case "error": stopPoll(); showError(s.error || "Something went wrong.", s); break;
  }
}

// Buttons
$("b-scan").onclick = async () => {
  $("e-pick").style.display = "none";
  const folder = $("folder").value.trim();
  if (!folder){ $("e-pick").textContent = "Type or paste a folder path first."; $("e-pick").style.display = "block"; return; }
  try {
    const op = await api("/api/scan", {folder});
    show("v-work");
    $("w-title").textContent = "Scanning\u2026";
    $("w-stage").textContent = "Opening the folder\u2026";
    $("w-fill").style.width = "4%";
    $("w-pct").textContent = "";
    startPoll(op.generation);
  } catch(e){
    $("e-pick").textContent = e.message;
    $("e-pick").style.display = "block";
  }
};
$("folder").addEventListener("keydown", e => { if (e.key === "Enter") $("b-scan").click(); });
$("b-cancel").onclick = () => api("/api/cancel", {generation: watch?.generation}).catch(()=>{});
$("b-sweep").onclick = async () => {
  try { const op = await api("/api/sweep", {generation: displayed?.generation}); show("v-work"); $("w-title").textContent = "Tidying copies into holding\u2026"; startPoll(op.generation); }
  catch(e){ showError(e.message, null); }
};
const undo = async () => {
  try { const op = await api("/api/undo", {generation: displayed?.generation}); show("v-work"); $("w-title").textContent = "Putting everything back\u2026"; startPoll(op.generation); }
  catch(e){ showError(e.message, null); }
};
$("b-undo1").onclick = undo;
$("b-undo2").onclick = undo;
$("b-undo3").onclick = undo;
$("b-undo4").onclick = undo;
const openHolding = async () => {
  try { await api("/api/open", {generation: displayed?.generation}); }
  catch(e){ showError(e.message, displayed); }
};
$("b-open").onclick = openHolding;
$("b-open-error").onclick = openHolding;
const again = () => { stopPoll(); displayed = null; show("v-pick"); };
$("b-again1").onclick = again;
$("b-again2").onclick = again;
$("b-again3").onclick = again;
$("b-back1").onclick = () => show("v-pick");
$("b-retry").onclick = again;

// Boot: load shortcuts, then reflect any in-progress state.
(async () => {
  const s = await status().catch(()=>null);
  if (!s){
    $("e-msg").textContent = "This window belongs to another Duplicate Sweep session. Open Duplicate Sweep again.";
    show("v-error");
    return;
  }
  chips = s.shortcuts || [];
  renderChips(s.default_folder);

  if (["scanning","sweeping","undoing"].includes(s.state)) startPoll(s.generation);
  else if (s.state === "scanned") renderResult(s);
  else if (s.state === "swept") renderDone(s);
  else if (s.state === "undone") renderUndone(s);
  else if (s.state === "error"){ showError(s.error || "Something went wrong.", s); }

})();
</script>
</body>
</html>
"""
