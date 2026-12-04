"use strict";

// ----------------------------------------------------------------- utilities
const $ = (sel) => document.querySelector(sel);
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(document.createElement(tag), props);
  for (const k of kids) node.append(k);
  return node;
};
const fmtBytes = (n) => {
  const u = ["B", "KB", "MB", "GB", "TB", "PB"];
  let i = 0; n = Number(n) || 0;
  while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(1)} ${u[i]}`;
};
const fmtNum = (n) => (Number(n) || 0).toLocaleString();

// State
let state = { servers: [], activeServer: null, activeDb: null, pendingCred: null };

// Disable/relabel a button while its action runs (prevents double-submits).
function btnBusy(sel, busy, labelBusy) {
  const b = $(sel);
  if (!b) return;
  if (busy) {
    b.disabled = true;
    if (labelBusy) { b.dataset.label = b.textContent; b.textContent = labelBusy; }
  } else {
    b.disabled = false;
    if (b.dataset.label) { b.textContent = b.dataset.label; delete b.dataset.label; }
  }
}
// Trigger a client-side download of some text as a file.
function downloadText(filename, text, type = "text/plain") {
  const blob = new Blob([text], { type });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

// In-flight handles so Stop can cancel the right thing.
let sqlAbort = null, cmpAbort = null;
let scrJobId = null, cloneJobId = null, diffJobId = null;
async function cancelJob(id) {
  if (id) { try { await api(`/api/jobs/${id}/cancel`, { method: "POST" }, false); } catch (_) {} }
}

// API wrapper. On HTTP 428 it opens the password modal, then retries once.
async function api(path, opts = {}, retry = true) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* no body */ }
  if (res.status === 428 && retry) {
    // Which server needs a password? Infer from the path or body.
    const server = inferServer(path, opts);
    const ok = await promptPassword(server);
    if (ok) return api(path, opts, false);
    throw new Error(data?.error || "Password required");
  }
  if (!res.ok) throw new Error(data?.error || `HTTP ${res.status}`);
  return data;
}

function inferServer(path, opts) {
  const m = path.match(/\/api\/servers\/([^/]+)/);
  if (m) return decodeURIComponent(m[1]);
  try {
    const b = JSON.parse(opts.body || "{}");
    return b.server || b.source_server || b.target_server || "";
  } catch (_) { return ""; }
}

// ------------------------------------------------------------ password modal
function promptPassword(server) {
  return new Promise((resolve) => {
    state.pendingCred = { server, resolve };
    $("#cred-server").textContent = server || "(unknown)";
    $("#cred-password").value = "";
    $("#cred-modal").hidden = false;
    $("#cred-password").focus();
  });
}
async function saveCred() {
  const { server, resolve } = state.pendingCred || {};
  const password = $("#cred-password").value;
  if (!password) return;
  try {
    await api("/api/credentials", {
      method: "POST",
      body: JSON.stringify({ server, password }),
    }, false);
    $("#cred-modal").hidden = true;
    state.pendingCred = null;
    await loadServers();          // refresh has_password badges
    resolve(true);
  } catch (e) { alert(e.message); }
}
function cancelCred() {
  const p = state.pendingCred;
  $("#cred-modal").hidden = true;
  state.pendingCred = null;
  if (p) p.resolve(false);
}

// -------------------------------------------------------------------- servers
async function loadServers() {
  state.servers = await api("/api/servers");
  // Sidebar
  const list = $("#server-list");
  list.innerHTML = "";
  for (const s of state.servers) {
    const li = el("li", {},
      el("div", {}, s.name),
      el("div", { className: "host" }, `${s.host}:${s.port} · ${s.user}`),
      s.has_password ? "" : el("div", { className: "badge" }, "no password"),
      securityNote(s),
    );
    li.onclick = () => selectServer(s.name);
    if (s.name === state.activeServer) li.classList.add("active");
    list.append(li);
  }
  // Populate server <select>s
  for (const id of ["#sql-server", "#scr-server", "#clone-src-server", "#clone-tgt-server",
                     "#cmp-src-server", "#cmp-tgt-server"]) {
    const sel = $(id);
    const cur = sel.value;
    sel.innerHTML = "";
    for (const s of state.servers) sel.append(el("option", { value: s.name }, s.name));
    if (cur) sel.value = cur;
  }
}

// Servers/databases with security_level: advance ask the OS to verify the user.
function securityNote(s) {
  if (s.security_level === "advance")
    return el("div", { className: "host", title: "Every action needs system verification" }, "🔒 advance security");
  const n = (s.secure_databases || []).length;
  if (n) return el("div", { className: "host", title: (s.secure_databases || []).join(", ") },
    `🔒 ${n} secured database${n === 1 ? "" : "s"}`);
  return "";
}
function isSecureDb(server, db) {
  const s = state.servers.find((x) => x.name === server);
  return !!s && (s.security_level === "advance" || (s.secure_databases || []).includes(db));
}

async function selectServer(name) {
  state.activeServer = name;
  state.activeDb = null;
  document.querySelectorAll("#server-list li").forEach((li) =>
    li.classList.toggle("active", li.firstChild.textContent === name));
  $("#browse-server").textContent = `· ${name}`;
  $("#browse-db").textContent = "";
  $("#table-list").innerHTML = "";
  $("#db-info").className = "dbinfo muted small";
  $("#db-info").textContent = "Select a database to see its details.";
  $("#db-actions").hidden = true;
  $("#sql-server").value = name;
  await loadDatabases();
}

async function loadDatabases() {
  const name = state.activeServer;
  if (!name) return;
  const box = $("#db-list");
  box.innerHTML = "<div class='list-item muted'>Loading…</div>";
  try {
    const dbs = await api(`/api/servers/${encodeURIComponent(name)}/databases`);
    box.innerHTML = "";
    if (!dbs.length) box.append(el("div", { className: "list-item muted" }, "No databases"));
    for (const db of dbs) {
      const item = el("div", { className: "list-item" }, el("span", {}, db.name));
      if (isSecureDb(name, db.name))
        item.append(el("span", { className: "meta", title: "Needs system verification" }, "🔒 advance"));
      if (db.name === state.activeDb) item.classList.add("active");
      item.onclick = () => selectDatabase(db.name, item);
      box.append(item);
    }
  } catch (e) { box.innerHTML = `<div class='list-item err'>${e.message}</div>`; }
}

function selectDatabase(db, itemNode) {
  state.activeDb = db;
  document.querySelectorAll("#db-list .list-item").forEach((n) => n.classList.remove("active"));
  if (itemNode) itemNode.classList.add("active");
  $("#browse-db").textContent = `· ${db}`;
  $("#db-actions").hidden = false;
  loadDbInfo(db);
  loadTables(db);
}

async function loadDbInfo(db) {
  const box = $("#db-info");
  box.className = "dbinfo muted small";
  box.textContent = "Loading details…";
  try {
    const i = await api(
      `/api/servers/${encodeURIComponent(state.activeServer)}/databases/${encodeURIComponent(db)}/info`);
    box.className = "dbinfo";
    const engines = Object.entries(i.engines || {}).map(([e, c]) => `${e} (${c})`).join(", ") || "—";
    const rows = [
      ["Tables", fmtNum(i.table_count)],
      ["Views", fmtNum(i.view_count)],
      ["Rows (approx)", fmtNum(i.total_rows)],
      ["Total size", fmtBytes(i.total_bytes)],
      ["Data / Index", `${fmtBytes(i.data_bytes)} / ${fmtBytes(i.index_bytes)}`],
      ["Charset", i.charset || "—"],
      ["Collation", i.collation || "—"],
      ["Engines", engines],
    ];
    box.innerHTML = "";
    for (const [k, v] of rows)
      box.append(el("div", { className: "kv" }, el("span", { className: "k" }, k), el("span", { className: "v" }, v)));
  } catch (e) { box.className = "dbinfo status err"; box.textContent = e.message; }
}

async function loadTables(db) {
  const box = $("#table-list");
  box.innerHTML = "<div class='list-item muted'>Loading…</div>";
  try {
    const tables = await api(
      `/api/servers/${encodeURIComponent(state.activeServer)}/databases/${encodeURIComponent(db)}/tables`);
    box.innerHTML = "";
    if (!tables.length) box.append(el("div", { className: "list-item muted" }, "No tables"));
    for (const t of tables) {
      box.append(el("div", { className: "list-item" },
        el("span", {}, t.name),
        el("span", { className: "meta" }, `${t.engine || "-"} · ${fmtNum(t.rows)} rows · ${fmtBytes(t.bytes)}`),
      ));
    }
  } catch (e) { box.innerHTML = `<div class='list-item err'>${e.message}</div>`; }
}

async function createDatabase() {
  if (!state.activeServer) return alert("Select a server first.");
  const name = prompt("New database name:");
  if (!name) return;
  try {
    await api(`/api/servers/${encodeURIComponent(state.activeServer)}/databases`, {
      method: "POST", body: JSON.stringify({ database: name }),
    });
    await loadDatabases();
  } catch (e) { alert(e.message); }
}

// Secure drop: the user must type the exact database name before Drop enables.
function openDropModal() {
  const db = state.activeDb;
  if (!db || !state.activeServer) return;
  $("#drop-db-name").textContent = db;
  $("#drop-server").textContent = state.activeServer;
  $("#drop-confirm").value = "";
  $("#drop-confirm").placeholder = db;
  $("#drop-status").textContent = "";
  $("#drop-ok").disabled = true;
  $("#drop-modal").hidden = false;
  $("#drop-confirm").focus();
}
function closeDropModal() {
  $("#drop-modal").hidden = true;
  $("#drop-confirm").value = "";
}
function dropConfirmMatches() {
  return !!state.activeDb && $("#drop-confirm").value === state.activeDb;
}
async function dropDatabase() {
  const db = state.activeDb;
  if (!dropConfirmMatches()) return;
  btnBusy("#drop-ok", true, "Dropping…");
  $("#drop-cancel").disabled = true;
  try {
    await api(`/api/servers/${encodeURIComponent(state.activeServer)}/databases/${encodeURIComponent(db)}`,
      { method: "DELETE", body: JSON.stringify({ confirm: db }) });
    closeDropModal();
    state.activeDb = null;
    $("#browse-db").textContent = "";
    $("#table-list").innerHTML = "";
    $("#db-actions").hidden = true;
    $("#db-info").className = "dbinfo status ok";
    $("#db-info").textContent = `Dropped database "${db}".`;
    await loadDatabases();
  } catch (e) {
    $("#drop-status").textContent = e.message;
  } finally {
    btnBusy("#drop-ok", false);
    $("#drop-ok").disabled = !dropConfirmMatches();
    $("#drop-cancel").disabled = false;
  }
}

// ------------------------------------------------------------------------ SQL
async function runSql() {
  const server = $("#sql-server").value;
  const sql = $("#sql-text").value.trim();
  const database = $("#sql-db").value.trim();
  const status = $("#sql-status");
  const out = $("#sql-result");
  if (!sql) return;
  status.className = "status"; status.textContent = "Running…"; out.innerHTML = "";
  btnBusy("#run-sql", true, "Running…");
  $("#stop-sql").hidden = false;
  sqlAbort = new AbortController();
  try {
    const r = await api("/api/query", {
      method: "POST", body: JSON.stringify({ server, sql, database }), signal: sqlAbort.signal,
    });
    if (r.columns && r.columns.length) {
      const table = el("table", { className: "result" });
      table.append(el("tr", {}, ...r.columns.map((c) => el("th", {}, c))));
      for (const row of r.rows)
        table.append(el("tr", {}, ...row.map((v) => el("td", {}, v === null ? "NULL" : v))));
      out.append(table);
      status.className = "status ok";
      status.textContent = `${fmtNum(r.rowcount)} row(s)` + (r.truncated ? " (showing first 1000)" : "");
    } else {
      status.className = "status ok";
      status.textContent = `OK — ${fmtNum(r.rowcount)} row(s) affected.`;
    }
  } catch (e) {
    if (e.name === "AbortError") { status.className = "status"; status.textContent = "Stopped."; }
    else { status.className = "status err"; status.textContent = e.message; }
  } finally {
    btnBusy("#run-sql", false);
    $("#stop-sql").hidden = true;
    sqlAbort = null;
  }
}
function stopSql() { if (sqlAbort) sqlAbort.abort(); }
function resetSql() {
  stopSql();
  $("#sql-text").value = "";
  $("#sql-result").innerHTML = "";
  $("#sql-status").textContent = "";
  $("#sql-status").className = "status";
}

// ------------------------------------------------------------------ db pickers
function hasPwd(server) {
  const s = state.servers.find((x) => x.name === server);
  return !!(s && s.has_password);
}

// Fill a <select> with the databases on `server`. Cached per server via a
// data attribute; pass {force:true} to reload (used on server change).
async function populateDbSelect(selectId, server, opts = {}) {
  const sel = $(selectId);
  if (!server) { sel.innerHTML = ""; return; }
  if (!opts.force && sel.dataset.loadedFor === server) return;
  const prev = sel.value;
  sel.disabled = true;
  sel.innerHTML = "<option>loading…</option>";
  try {
    const dbs = await api(`/api/servers/${encodeURIComponent(server)}/databases`);
    sel.innerHTML = "";
    if (opts.blankLabel) sel.append(el("option", { value: "" }, opts.blankLabel));
    if (opts.newOption) sel.append(el("option", { value: "__new__" }, "➕ New database…"));
    for (const db of dbs) sel.append(el("option", { value: db.name }, db.name));
    sel.dataset.loadedFor = server;
    if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
  } catch (e) {
    sel.innerHTML = "";
    sel.append(el("option", { value: "" }, `(error: ${e.message})`));
    sel.dataset.loadedFor = "";
  } finally {
    sel.disabled = false;
  }
}

function onCloneTargetChange() {
  const isNew = $("#clone-tgt-db").value === "__new__";
  $("#clone-tgt-db-new").hidden = !isNew;
  if (isNew) $("#clone-tgt-db-new").focus();
}
// Resolve the chosen clone target name ("" = same as source).
function cloneTargetDb() {
  const v = $("#clone-tgt-db").value;
  return v === "__new__" ? $("#clone-tgt-db-new").value.trim() : v;
}

// Populate a tab's db pickers for the currently selected servers (lazy).
function fillCloneDbs(force = false) {
  populateDbSelect("#clone-src-db", $("#clone-src-server").value, { force });
  populateDbSelect("#clone-tgt-db", $("#clone-tgt-server").value,
    { force, blankLabel: "(same as source)", newOption: true });
}
function fillCompareDbs(force = false) {
  populateDbSelect("#cmp-src-db", $("#cmp-src-server").value, { force });
  populateDbSelect("#cmp-tgt-db", $("#cmp-tgt-server").value, { force });
}
function fillSqlDb(force = false) {
  populateDbSelect("#sql-db", $("#sql-server").value, { force, blankLabel: "(none)" });
}

// ---------------------------------------------------------------------- clone
function esc(s) {
  return String(s ?? "").replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}
function renderProgress(job) {
  if (job.total > 0) {
    const pct = Math.min(100, Math.round((job.done / job.total) * 100));
    const cur = job.current ? ` · ${esc(job.current)}` : "";
    return `<div>${job.done} / ${job.total} tables (${pct}%)${cur} — ${job.elapsed}s</div>`
      + `<div class="bar"><div class="bar-fill" style="width:${pct}%"></div></div>`;
  }
  // No total yet (e.g. preparing) — fall back to elapsed.
  return `Running… (${job.elapsed}s)`;
}

let clonePoll = null;
async function startClone() {
  const payload = {
    source_server: $("#clone-src-server").value,
    source_db: $("#clone-src-db").value,
    target_server: $("#clone-tgt-server").value,
    target_db: cloneTargetDb(),
    strategy: $("#clone-strategy").value,
    drop_existing: $("#clone-drop").checked,
    exclude: $("#clone-exclude").value.split(",").map((s) => s.trim()).filter(Boolean),
  };
  const status = $("#clone-status");
  if (!payload.source_db) { status.className = "status err"; status.textContent = "Source database is required."; return; }
  if ($("#clone-tgt-db").value === "__new__" && !payload.target_db) {
    status.className = "status err"; status.textContent = "Enter a name for the new target database."; return;
  }
  const dest = payload.target_db || payload.source_db;
  let msg = `Clone ${payload.source_server}/${payload.source_db} → ${payload.target_server}/${dest}`;
  if (payload.drop_existing) msg += " (dropping existing target)";
  if (!confirm(msg + "?")) return;

  status.className = "status"; status.textContent = "Starting…";
  btnBusy("#start-clone", true, "Cloning…");
  $("#stop-clone").hidden = false;
  try {
    const { job_id } = await api("/api/clone", { method: "POST", body: JSON.stringify(payload) });
    cloneJobId = job_id;
    pollJob(job_id);
  } catch (e) { status.className = "status err"; status.textContent = e.message; cloneDone(); }
}
function cloneDone() {
  btnBusy("#start-clone", false);
  $("#stop-clone").hidden = true;
  cloneJobId = null;
}
async function stopClone() {
  if (!cloneJobId) return;
  $("#clone-status").textContent = "Stopping…";
  await cancelJob(cloneJobId);
}
function resetClone() {
  if (clonePoll) { clearInterval(clonePoll); clonePoll = null; }
  cloneDone();
  $("#clone-status").textContent = ""; $("#clone-status").className = "status";
  $("#clone-log").hidden = true; $("#clone-log").textContent = "";
}

function pollJob(jobId) {
  const log = $("#clone-log");
  const status = $("#clone-status");
  log.hidden = false;
  if (clonePoll) clearInterval(clonePoll);
  const tick = async () => {
    try {
      const job = await api(`/api/jobs/${jobId}`, {}, false);
      log.textContent = job.log.join("\n");
      log.scrollTop = log.scrollHeight;
      if (job.status === "running") {
        status.className = "status";
        status.innerHTML = renderProgress(job);
      } else {
        clearInterval(clonePoll); clonePoll = null;
        status.className = "status " + (job.status === "success" ? "ok" : "err");
        status.textContent = jobIcon(job.status) + job.detail + ` (${job.elapsed}s)`;
        if (job.status === "success" && state.activeServer) loadDatabases();
        cloneDone();
      }
    } catch (e) { clearInterval(clonePoll); clonePoll = null; status.className = "status err"; status.textContent = e.message; cloneDone(); }
  };
  tick();
  clonePoll = setInterval(tick, 1000);
}
// Icon for a finished job status (success / failed / cancelled).
function jobIcon(s) { return s === "success" ? "✓ " : (s === "cancelled" ? "■ " : "✗ "); }

// --------------------------------------------------------------------- compare
let cmpStatements = [];
async function runCompare() {
  const status = $("#cmp-status");
  const payload = {
    source_server: $("#cmp-src-server").value,
    source_db: $("#cmp-src-db").value.trim(),
    target_server: $("#cmp-tgt-server").value,
    target_db: $("#cmp-tgt-db").value.trim(),
  };
  if (!payload.source_db) { status.className = "status err"; status.textContent = "Source database is required."; return; }
  status.className = "status"; status.textContent = "Comparing…";
  $("#cmp-result").hidden = true;
  $("#cmp-apply-log").hidden = true;
  $("#cmp-apply-status").textContent = "";
  btnBusy("#run-compare", true, "Comparing…");
  $("#stop-compare").hidden = false;
  cmpAbort = new AbortController();
  try {
    const r = await api("/api/diff", { method: "POST", body: JSON.stringify(payload), signal: cmpAbort.signal });
    cmpStatements = r.statements;
    if (!cmpStatements.length) {
      status.className = "status ok";
      status.textContent = "Target already matches source — no changes needed.";
      return;
    }
    status.className = "status ok";
    status.textContent = `${r.total} statement(s), ${r.destructive} destructive.`;
    $("#cmp-result").hidden = false;
    renderStatements();
  } catch (e) {
    if (e.name === "AbortError") { status.className = "status"; status.textContent = "Stopped."; }
    else { status.className = "status err"; status.textContent = e.message; }
  } finally {
    btnBusy("#run-compare", false);
    $("#stop-compare").hidden = true;
    cmpAbort = null;
  }
}
function stopCompare() { if (cmpAbort) cmpAbort.abort(); }
function resetCompare() {
  stopCompare();
  if (diffPoll) { clearInterval(diffPoll); diffPoll = null; }
  applyDone();
  cmpStatements = [];
  $("#cmp-result").hidden = true;
  $("#cmp-status").textContent = ""; $("#cmp-status").className = "status";
  $("#cmp-apply-status").textContent = ""; $("#cmp-apply-status").className = "status";
  $("#cmp-apply-log").hidden = true; $("#cmp-apply-log").textContent = "";
}

function renderStatements() {
  const incl = $("#cmp-destructive").checked;
  const box = $("#cmp-statements");
  const shown = cmpStatements.filter((s) => incl || !s.destructive);
  box.innerHTML = "";
  if (!shown.length) { box.append(el("div", { className: "muted" }, "No statements for the current selection.")); }
  for (const s of shown) {
    const line = el("div", { className: "stmt" + (s.destructive ? " destructive" : "") },
      el("span", { className: "cat" }, s.category), s.sql + ";");
    box.append(line);
  }
  const n = shown.length;
  const d = shown.filter((s) => s.destructive).length;
  $("#apply-diff").textContent = `Apply ${n} statement(s) to target` + (d ? ` (${d} destructive)` : "");
  $("#apply-diff").disabled = n === 0;
}

function downloadDiffSql() {
  const incl = $("#cmp-destructive").checked;
  const shown = cmpStatements.filter((s) => incl || !s.destructive);
  if (!shown.length) return;
  const src = $("#cmp-src-server").value + "/" + $("#cmp-src-db").value;
  const tgt = $("#cmp-tgt-server").value + "/" + $("#cmp-tgt-db").value;
  // Idempotent + FK-safe script for hand deployment. No USE statement — the
  // guards use DATABASE(), so the file targets whatever db you run it against.
  const header =
    `-- Schema diff generated by dbtool (idempotent, FK-safe)\n` +
    `-- Run on target to match source:  mysql <target-db> < this.sql\n` +
    `-- source: ${src}\n` +
    `-- target: ${tgt}\n\n`;
  const body = shown.map((s) => s.idempotent || (s.sql.trim().replace(/;?\s*$/, ";")))
    .join("\n\n");
  const text = header +
    "SET FOREIGN_KEY_CHECKS = 0;\n\n" +
    body +
    "\n\nSET FOREIGN_KEY_CHECKS = 1;\n";

  const name = `${$("#cmp-src-db").value || "source"}_to_${$("#cmp-tgt-db").value || "target"}.sql`;
  downloadText(name, text, "application/sql");
}

let diffPoll = null;
async function applyDiff() {
  const include = $("#cmp-destructive").checked;
  const shown = cmpStatements.filter((s) => include || !s.destructive);
  if (!shown.length) return;
  const d = shown.filter((s) => s.destructive).length;
  let msg = `Run ${shown.length} statement(s) on ${$("#cmp-tgt-server").value}/${$("#cmp-tgt-db").value.trim() || $("#cmp-src-db").value.trim()}?`;
  if (d) msg += `\n\nThis INCLUDES ${d} destructive DROP statement(s). This cannot be undone.`;
  if (!confirm(msg)) return;

  const status = $("#cmp-apply-status");
  const log = $("#cmp-apply-log");
  status.className = "status"; status.textContent = "Starting…";
  btnBusy("#apply-diff", true, "Applying…");
  $("#stop-apply").hidden = false;
  const payload = {
    source_server: $("#cmp-src-server").value,
    source_db: $("#cmp-src-db").value.trim(),
    target_server: $("#cmp-tgt-server").value,
    target_db: $("#cmp-tgt-db").value.trim(),
    include_destructive: include,
  };
  try {
    const { job_id } = await api("/api/diff/apply", { method: "POST", body: JSON.stringify(payload) });
    diffJobId = job_id;
    log.hidden = false;
    if (diffPoll) clearInterval(diffPoll);
    const tick = async () => {
      const job = await api(`/api/jobs/${job_id}`, {}, false);
      log.textContent = job.log.join("\n");
      log.scrollTop = log.scrollHeight;
      if (job.status === "running") {
        status.className = "status"; status.innerHTML = renderProgress(job).replace(/tables/g, "statements");
      } else {
        clearInterval(diffPoll); diffPoll = null;
        status.className = "status " + (job.status === "success" ? "ok" : (job.status === "cancelled" ? "" : "err"));
        status.textContent = jobIcon(job.status) + job.detail + ` (${job.elapsed}s)`;
        applyDone();
        if (job.status === "success") runCompare();  // refresh — should now be empty
      }
    };
    tick();
    diffPoll = setInterval(tick, 1000);
  } catch (e) { status.className = "status err"; status.textContent = e.message; applyDone(); }
}
function applyDone() {
  btnBusy("#apply-diff", false);
  $("#stop-apply").hidden = true;
  diffJobId = null;
}
async function stopApply() {
  if (!diffJobId) return;
  $("#cmp-apply-status").textContent = "Stopping…";
  await cancelJob(diffJobId);
}

// ---------------------------------------------------------------------- script
async function fillScriptDbs(force = false) {
  const server = $("#scr-server").value;
  const box = $("#scr-dblist");
  if (!server) { box.innerHTML = ""; return; }
  if (!force && box.dataset.loadedFor === server) return;
  box.innerHTML = "<div class='muted' style='padding:.5rem'>loading…</div>";
  try {
    const dbs = await api(`/api/servers/${encodeURIComponent(server)}/databases`);
    box.innerHTML = "";
    if (!dbs.length) box.append(el("div", { className: "muted", style: "padding:.5rem" }, "No databases"));
    for (const db of dbs) {
      const cb = el("input", { type: "checkbox", value: db.name, className: "scr-db" });
      cb.addEventListener("change", updateScriptCount);
      box.append(el("label", { className: "dbcheck" }, cb, " " + db.name));
    }
    box.dataset.loadedFor = server;
    $("#scr-all").checked = false;
    updateScriptCount();
  } catch (e) {
    box.innerHTML = `<div class='err' style='padding:.5rem'>${esc(e.message)}</div>`;
    box.dataset.loadedFor = "";
  }
}
function scriptSelectedDbs() {
  return [...document.querySelectorAll("#scr-dblist .scr-db:checked")].map((c) => c.value);
}
function updateScriptCount() {
  const n = scriptSelectedDbs().length;
  const total = document.querySelectorAll("#scr-dblist .scr-db").length;
  $("#scr-count").textContent = `${n} / ${total} selected`;
}

let scrPoll = null;
async function runScript() {
  const server = $("#scr-server").value;
  const dbs = scriptSelectedDbs();
  const sql = $("#scr-sql").value;
  const status = $("#scr-status");
  const log = $("#scr-log");
  if (!dbs.length) { status.className = "status err"; status.textContent = "Select at least one database."; return; }
  if (!sql.trim()) { status.className = "status err"; status.textContent = "Enter or load a SQL script."; return; }
  if (!confirm(`Run this script on ${dbs.length} database(s) on "${server}"?\n\nThis runs the full script against EACH database and cannot be undone.`)) return;

  status.className = "status"; status.textContent = "Starting…";
  btnBusy("#scr-run", true, "Running…");
  $("#scr-stop").hidden = false;
  try {
    const { job_id } = await api("/api/run-script", {
      method: "POST", body: JSON.stringify({ server, databases: dbs, sql }),
    });
    scrJobId = job_id;
    log.hidden = false;
    $("#scr-download").hidden = false;
    if (scrPoll) clearInterval(scrPoll);
    const tick = async () => {
      const job = await api(`/api/jobs/${job_id}`, {}, false);
      log.textContent = job.log.join("\n");
      log.scrollTop = log.scrollHeight;
      if (job.status === "running") {
        status.className = "status"; status.innerHTML = renderProgress(job).replace(/tables/g, "databases");
      } else {
        clearInterval(scrPoll); scrPoll = null;
        status.className = "status " + (job.status === "success" ? "ok" : (job.status === "cancelled" ? "" : "err"));
        status.textContent = jobIcon(job.status) + job.detail + ` (${job.elapsed}s)`;
        scriptDone();
      }
    };
    tick();
    scrPoll = setInterval(tick, 1000);
  } catch (e) { status.className = "status err"; status.textContent = e.message; scriptDone(); }
}
function scriptDone() {
  btnBusy("#scr-run", false);
  $("#scr-stop").hidden = true;
  scrJobId = null;
}
async function stopScript() {
  if (!scrJobId) return;
  $("#scr-status").textContent = "Stopping…";
  await cancelJob(scrJobId);
}
// Clears the last run's status and log only (used before loading a session).
function resetScriptRun() {
  if (scrPoll) { clearInterval(scrPoll); scrPoll = null; }
  scriptDone();
  $("#scr-status").textContent = ""; $("#scr-status").className = "status";
  $("#scr-log").hidden = true; $("#scr-log").textContent = "";
  $("#scr-download").hidden = true;
}
// Reset button: the whole section back to its initial state, loaded session included.
function resetScript() {
  resetScriptRun();
  $("#scr-session").value = "";
  $("#scr-session-name").value = "";
  $("#scr-session-sql").checked = true;
  $("#scr-sql").value = "";
  $("#scr-file").value = "";
  $("#scr-all").checked = false;
  const pw = state.servers.find((s) => s.has_password) || state.servers[0];
  const server = pw ? pw.name : "";
  if (server && $("#scr-server").value !== server) {
    $("#scr-server").value = server;
    fillScriptDbs(true);
  } else {
    document.querySelectorAll("#scr-dblist .scr-db").forEach((c) => { c.checked = false; });
    updateScriptCount();
  }
}
function downloadScriptLog() {
  const text = $("#scr-log").textContent;
  if (!text.trim()) return;
  const server = $("#scr-server").value || "server";
  const stamp = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
  const header =
    `# dbtool script execution log\n` +
    `# server: ${server}\n` +
    `# generated: ${new Date().toLocaleString()}\n\n`;
  downloadText(`script_log_${server}_${stamp}.txt`, header + text + "\n");
}

// ------------------------------------------------------------ script sessions
let scrSessions = [];
function scrMsg(text, cls = "") {
  const st = $("#scr-status");
  st.className = "status" + (cls ? " " + cls : "");
  st.textContent = text;
}
async function loadScriptSessions(selectName) {
  const sel = $("#scr-session");
  const cur = selectName ?? sel.value;
  try { scrSessions = await api("/api/script-sessions", {}, false); }
  catch (e) { scrMsg(e.message, "err"); return; }
  sel.innerHTML = "";
  sel.append(el("option", { value: "" }, scrSessions.length ? "(choose a session)" : "(no saved sessions)"));
  for (const s of scrSessions) {
    const extra = `${s.databases.length} db${s.databases.length === 1 ? "" : "s"}${s.sql ? " + SQL" : ""}`;
    sel.append(el("option", { value: s.name }, `${s.name} — ${s.server}, ${extra}`));
  }
  sel.value = scrSessions.some((s) => s.name === cur) ? cur : "";
}
async function loadScriptSession() {
  const name = $("#scr-session").value;
  const s = scrSessions.find((x) => x.name === name);
  if (!s) { scrMsg("Choose a session to load.", "err"); return; }
  if (!state.servers.some((x) => x.name === s.server)) {
    scrMsg(`Server "${s.server}" from this session is not in the config.`, "err"); return;
  }
  resetScriptRun();
  $("#scr-server").value = s.server;
  await fillScriptDbs(true);
  if ($("#scr-dblist").dataset.loadedFor !== s.server) {
    scrMsg(`Could not load databases for "${s.server}" — session not applied.`, "err"); return;
  }
  const wanted = new Set(s.databases);
  const boxes = [...document.querySelectorAll("#scr-dblist .scr-db")];
  boxes.forEach((c) => { c.checked = wanted.has(c.value); });
  const found = new Set(boxes.map((c) => c.value));
  const missing = s.databases.filter((d) => !found.has(d));
  $("#scr-all").checked = boxes.length > 0 && boxes.every((c) => c.checked);
  updateScriptCount();
  if (s.sql) { $("#scr-sql").value = s.sql; $("#scr-file").value = ""; }
  $("#scr-session-name").value = s.name;
  $("#scr-session-sql").checked = !!s.sql;
  const parts = [`Loaded session "${s.name}".`];
  if (!s.sql) parts.push("No SQL saved — enter or browse a script.");
  if (missing.length) parts.push(`Not found on server: ${missing.join(", ")}.`);
  scrMsg(parts.join(" "), missing.length ? "err" : "ok");
}
async function saveScriptSession() {
  const name = $("#scr-session-name").value.trim();
  const server = $("#scr-server").value;
  const databases = scriptSelectedDbs();
  const includeSql = $("#scr-session-sql").checked;
  const sql = $("#scr-sql").value;
  if (!name) { scrMsg("Enter a session name.", "err"); $("#scr-session-name").focus(); return; }
  if (!databases.length) { scrMsg("Select at least one database.", "err"); return; }
  if (scrSessions.some((s) => s.name === name) && !confirm(`Overwrite session "${name}"?`)) return;
  btnBusy("#scr-session-save", true, "Saving…");
  try {
    await api("/api/script-sessions", {
      method: "POST",
      body: JSON.stringify({ name, server, databases, sql: includeSql ? sql : null }),
    }, false);
    await loadScriptSessions(name);
    scrMsg(`Saved session "${name}" (${databases.length} database(s)${includeSql && sql.trim() ? " + SQL" : ""}).`, "ok");
  } catch (e) { scrMsg(e.message, "err"); }
  finally { btnBusy("#scr-session-save", false); }
}
async function deleteScriptSession() {
  const name = $("#scr-session").value;
  if (!name) { scrMsg("Choose a session to delete.", "err"); return; }
  if (!confirm(`Delete session "${name}"? This cannot be undone.`)) return;
  try {
    await api(`/api/script-sessions/${encodeURIComponent(name)}`, { method: "DELETE" }, false);
    await loadScriptSessions("");
    scrMsg(`Deleted session "${name}".`, "ok");
  } catch (e) { scrMsg(e.message, "err"); }
}

// ----------------------------------------------------------------------- jobs
async function loadJobs() {
  const box = $("#jobs-list");
  box.innerHTML = "<div class='list-item muted'>Loading…</div>";
  try {
    const jobs = await api("/api/jobs", {}, false);
    box.innerHTML = "";
    if (!jobs.length) box.append(el("div", { className: "list-item muted" }, "No jobs yet"));
    for (const j of jobs) {
      const prog = j.total > 0 ? `${j.done}/${j.total} tables · ` : "";
      box.append(el("div", { className: "list-item" },
        el("span", {}, el("span", { className: "pill " + j.status }, j.status), " " + j.title),
        el("span", { className: "meta" }, `${prog}${j.elapsed}s`),
      ));
    }
  } catch (e) { box.innerHTML = `<div class='list-item err'>${e.message}</div>`; }
}

// ------------------------------------------------------------------------ tabs
function setupTabs() {
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.onclick = () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
      tab.classList.add("active");
      $(`#panel-${tab.dataset.tab}`).classList.add("active");
      if (tab.dataset.tab === "jobs") loadJobs();
      if (tab.dataset.tab === "sql") fillSqlDb();
      if (tab.dataset.tab === "script") fillScriptDbs();
      if (tab.dataset.tab === "clone") fillCloneDbs();
      if (tab.dataset.tab === "compare") fillCompareDbs();
    };
  });
}

// ------------------------------------------------------------------------ init
function init() {
  setupTabs();
  $("#refresh-dbs").onclick = loadDatabases;
  $("#new-db-btn").onclick = createDatabase;
  $("#drop-db-btn").onclick = openDropModal;
  $("#drop-cancel").onclick = closeDropModal;
  $("#drop-ok").onclick = dropDatabase;
  $("#drop-confirm").addEventListener("input", () => { $("#drop-ok").disabled = !dropConfirmMatches(); });
  $("#drop-confirm").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && dropConfirmMatches()) dropDatabase();
    if (e.key === "Escape") closeDropModal();
  });
  $("#run-sql").onclick = runSql;
  $("#start-clone").onclick = startClone;
  $("#run-compare").onclick = runCompare;
  $("#cmp-destructive").onchange = renderStatements;
  $("#apply-diff").onclick = applyDiff;
  $("#download-diff").onclick = downloadDiffSql;
  // Stop / Reset controls
  $("#stop-sql").onclick = stopSql;
  $("#reset-sql").onclick = resetSql;
  $("#scr-stop").onclick = stopScript;
  $("#scr-reset").onclick = resetScript;
  $("#scr-download").onclick = downloadScriptLog;
  $("#stop-clone").onclick = stopClone;
  $("#reset-clone").onclick = resetClone;
  $("#stop-compare").onclick = stopCompare;
  $("#reset-compare").onclick = resetCompare;
  $("#stop-apply").onclick = stopApply;
  $("#refresh-jobs").onclick = loadJobs;
  // Repopulate db dropdowns when a server is changed.
  $("#clone-src-server").addEventListener("change", () =>
    populateDbSelect("#clone-src-db", $("#clone-src-server").value, { force: true }));
  $("#clone-tgt-server").addEventListener("change", () =>
    populateDbSelect("#clone-tgt-db", $("#clone-tgt-server").value,
      { force: true, blankLabel: "(same as source)", newOption: true }));
  $("#clone-tgt-db").addEventListener("change", onCloneTargetChange);
  $("#cmp-src-server").addEventListener("change", () =>
    populateDbSelect("#cmp-src-db", $("#cmp-src-server").value, { force: true }));
  $("#cmp-tgt-server").addEventListener("change", () =>
    populateDbSelect("#cmp-tgt-db", $("#cmp-tgt-server").value, { force: true }));
  $("#sql-server").addEventListener("change", () => fillSqlDb(true));
  $("#scr-server").addEventListener("change", () => fillScriptDbs(true));
  $("#scr-all").addEventListener("change", () => {
    document.querySelectorAll("#scr-dblist .scr-db").forEach((c) => { c.checked = $("#scr-all").checked; });
    updateScriptCount();
  });
  $("#scr-file").addEventListener("change", () => {
    const f = $("#scr-file").files[0];
    if (!f) return;
    const r = new FileReader();
    r.onload = () => { $("#scr-sql").value = r.result; };
    r.readAsText(f);
  });
  $("#scr-clear").addEventListener("click", () => { $("#scr-sql").value = ""; $("#scr-file").value = ""; });
  $("#scr-run").addEventListener("click", runScript);
  $("#scr-session-load").addEventListener("click", loadScriptSession);
  $("#scr-session-save").addEventListener("click", saveScriptSession);
  $("#scr-session-delete").addEventListener("click", deleteScriptSession);
  loadScriptSessions();
  $("#cred-save").onclick = saveCred;
  $("#cred-cancel").onclick = cancelCred;
  $("#cred-password").addEventListener("keydown", (e) => { if (e.key === "Enter") saveCred(); });
  loadServers().then(() => {
    // Default clone/compare servers to one with a stored password so opening
    // those tabs loads db lists without an immediate password prompt.
    const pw = state.servers.find((s) => s.has_password);
    if (pw) {
      for (const id of ["#clone-src-server", "#clone-tgt-server",
                        "#cmp-src-server", "#cmp-tgt-server", "#sql-server",
                        "#scr-server"]) {
        $(id).value = pw.name;
      }
    }
  });
}
document.addEventListener("DOMContentLoaded", init);
