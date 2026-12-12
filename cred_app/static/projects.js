/* Projects grid (staff only): spreadsheet-style view of the official project register.
   Merge-only saves: each edit PATCHes just the one cell that changed (plus the row's updated_at for conflict checks).
   The page holds no data until the admin session is verified; every call goes to /cred/api/admin/* (cookie auth). */
(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const COLS = [
    ["project_code", "Project", { ro: true, w: 80 }], ["customer_signed_date", "Customer Signed Date", { kind: "date", w: 110 }],
    ["practice_name", "Practice"], ["products", "Products", { kind: "products" }],
    ["provider_count", "Qwilr # Providers", { kind: "int", num: true }], ["payer_count", "# Payers", { kind: "int", num: true }],
    ["tcv_cents", "TCV $", { kind: "money", num: true }], ["project_tier", "Tier", { ro: true, kind: "tier", w: 90 }],
    ["status", "Status", { kind: "status" }], ["leads_needed", "Leads needed", { ro: true, kind: "leads" }],
    ["ae_name", "AE"], ["ae_email", "AE email"], ["consulting_lead", "Consulting Lead"], ["credentialing_lead", "Credentialing Lead"],
    ["rcm_lead", "RCM Lead"], ["lead_info", "Lead assigned by", { ro: true }], ["pm_email", "Project Manager"],
    ["consulting_manager_email", "Consulting Manager"], ["cred_manager_email", "Credentialing Manager"], ["rcm_manager_email", "RCM Manager"],
    ["kickoff_date", "Kickoff", { kind: "date" }], ["target_go_live", "Target go-live", { kind: "date" }], ["eta", "ETA", { kind: "date" }],
    ["project_cents", "Project $", { kind: "money", num: true }], ["first_pmt_cents", "First Pmt", { kind: "money", num: true }], ["mrr_est_cents", "MRR Est. $", { kind: "money", num: true }],
    ["first_payment_status", "First payment", { ro: true }], ["message_count", "Emails", { ro: true, num: true }],
    ["contact_name", "Customer contact"], ["contact_email", "Contact email"], ["contact_phone", "Contact phone"],
    ["deal_id", "Deal id"], ["hubspot_deal_id", "HubSpot deal"], ["chs_customer_id", "CHS Customer ID"], ["hubspot_company_id", "HubSpot Company ID"], ["legal_name", "Legal name"], ["notes", "Notes"],
    ["created_at", "Created", { ro: true, kind: "ts" }], ["updated_at", "Updated", { ro: true, kind: "ts" }], ["updated_by", "Updated by", { ro: true }],
  ];
  let ROWS = [], META = {}, sortKey = "project_code", sortDir = -1, sel = null, editing = null;
  const me = $("#me");
  me.value = localStorage.getItem("chs_staff_name") || "";
  me.addEventListener("change", () => localStorage.setItem("chs_staff_name", me.value.trim()));
  // SSO: the change log uses the signed-in Google account, so the typed-name box is replaced by the e-mail.
  const SSO = fetch("/auth/me", { credentials: "same-origin" }).then((r) => r.json()).catch(() => ({ mode: "password" }));   // sso = Google sign-in (default)
  SSO.then(async (m) => { if (m.mode === "sso" && m.email) { me.value = m.email; me.readOnly = true; me.title = "Changes are logged under your Google account"; } });

  async function api(method, path, body) {
    const r = await fetch("/cred/api/admin" + path, { method, credentials: "same-origin",
      headers: Object.assign({ "X-Staff-Name": me.value.trim() }, body ? { "Content-Type": "application/json" } : {}),
      body: body ? JSON.stringify(body) : undefined });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(d.detail || "Something went wrong."); e.status = r.status; throw e; }
    return d;
  }
  function toast(m) { const t = $("#toast"); t.textContent = m; t.classList.remove("hidden"); clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.add("hidden"), 3500); }
  const fmtTs = (v) => { if (!v) return ""; const d = new Date(v); return isNaN(d) ? String(v) : d.toLocaleString("en-US", { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short" }); };
  const LEAD_LABEL = { consulting: "Consulting", credentialing: "Credentialing", rcm: "RCM" };
  function show(v, c, row) {
    const o = c[2] || {};
    if (o.kind === "leads" && row && row.project_tier === "Commission") return '<span class="pill tier-commission">No action required</span>';
    if (o.kind === "leads") return (v || []).length ? (v || []).map((p) => `<span class="pill warn">${esc(p)}</span>`).join(" ") : '<span class="pill ok">assigned</span>';
    if (o.kind === "ts") return esc(fmtTs(v));
    if (o.kind === "tier") return v ? `<span class="pill tier-${esc(String(v).toLowerCase())}">${esc(v)}</span>` : "";
    if (o.kind === "money") {
      if (v === null || v === undefined || v === "") return "";
      const d = Number(v) / 100;
      return esc(d.toLocaleString("en-US", { style: "currency", currency: "USD", minimumFractionDigits: d % 1 ? 2 : 0, maximumFractionDigits: 2 }));
    }
    if (o.kind === "int") return v === null || v === undefined || v === "" ? "" : (String(v).toUpperCase() === "N/A" ? "N/A" : esc(Number(v).toLocaleString("en-US")));
    return esc(v ?? "");
  }

  // ---------------------------------------------------------------- load + filter + sort
  async function load() {
    try { const d = await api("GET", "/projects"); ROWS = d.rows; META = d; fillFilters(); paint(); $("#grid-wrap").classList.remove("hidden"); $("#login").classList.add("hidden"); $("#logout").classList.remove("hidden"); }
    catch (e) { if (e.status === 401 && (await SSO).mode === "sso") { location.href = "/auth/google/login?next=" + encodeURIComponent(location.pathname); return; } if (e.status === 401) { $("#login").classList.remove("hidden"); $("#grid-wrap").classList.add("hidden"); } else toast(e.message); }
  }
  function fillFilters() {
    const s = $("#f-status"); if (s.options.length > 1) return;
    (META.statuses || []).forEach((x) => s.insertAdjacentHTML("beforeend", `<option>${esc(x)}</option>`));
  }
  function visible() {
    const q = $("#q").value.trim().toLowerCase(), st = $("#f-status").value, pr = $("#f-product").value, tr = $("#f-tier").value, test = $("#f-test").checked;
    let rows = ROWS.filter((r) => (test || !r.is_test) && (!st || r.status === st) && (!tr || (tr === "__none" ? !r.project_tier : tr === "__pg" ? (!r.project_tier || r.project_tier === "Platinum" || r.project_tier === "Gold") : r.project_tier === tr))
      && (!pr || (pr === "__leads" ? (r.leads_needed || []).length : String(r.products || "").split(",").includes(pr)))
      && (!q || COLS.some(([k]) => String(Array.isArray(r[k]) ? r[k].join(" ") : r[k] ?? "").toLowerCase().includes(q))));
    rows = rows.slice().sort((a, b) => {
      const x = a[sortKey], y = b[sortKey];
      const xv = Array.isArray(x) ? x.length : x ?? "", yv = Array.isArray(y) ? y.length : y ?? "";
      return (typeof xv === "number" && typeof yv === "number" ? xv - yv : String(xv).localeCompare(String(yv), undefined, { numeric: true })) * sortDir;
    });
    return rows;
  }
  function paint() {
    $("#ghead").innerHTML = `<tr><th class="rn">#</th>${COLS.map(([k, label]) => `<th data-sort="${k}" class="${sortKey === k ? (sortDir > 0 ? "sorted-asc" : "sorted-desc") : ""}"><span>${esc(label)}</span></th>`).join("")}<th class="act"><span>Row</span></th></tr>`;
    const rows = visible();
    $("#gbody").innerHTML = rows.map((r, i) => `<tr data-id="${r.id}" class="${r.is_test ? "is-test" : ""}"><td class="rn" title="${r.is_test ? "test row" : ""}">${i + 1}</td>${COLS.map((c) => {
      const ro = (c[2] || {}).ro || !(META.editable || []).includes(c[0]);
      return `<td data-k="${c[0]}" class="${ro ? "ro" : "ed"}" tabindex="-1"><span class="cv">${show(r[c[0]], c, r)}</span></td>`;
    }).join("")}<td class="act"><button type="button" data-open="${r.id}" title="Open details">📂</button><button type="button" data-del="${r.id}" title="Delete row">🗑</button></td></tr>`).join("")
      || `<tr><td class="rn"></td><td colspan="${COLS.length + 1}"><span class="cv">No projects match. Projects are created automatically when a customer finishes onboarding steps 1-4, or add one with + Add row.</span></td></tr>`;
    $("#count").textContent = `${rows.length} of ${ROWS.filter((r) => $("#f-test").checked || !r.is_test).length} projects`;
    if (sel) { const td = cell(sel.id, sel.k); if (td) td.classList.add("sel"); }
  }
  const cell = (id, k) => document.querySelector(`#gbody tr[data-id="${id}"] td[data-k="${k}"]`);
  const rowOf = (id) => ROWS.find((r) => r.id === +id);

  // ---------------------------------------------------------------- selection + editing
  function select(td) {
    document.querySelectorAll("#gbody td.sel").forEach((x) => x.classList.remove("sel"));
    if (!td) { sel = null; return; }
    td.classList.add("sel"); td.focus({ preventScroll: false });
    sel = { id: +td.parentElement.dataset.id, k: td.dataset.k };
  }
  function startEdit(td, initial) {
    if (!td || td.classList.contains("ro") || editing) return;
    const r = rowOf(td.parentElement.dataset.id), k = td.dataset.k, c = COLS.find((x) => x[0] === k), o = (c && c[2]) || {};
    const cur = r[k] ?? "";
    let input;
    if (o.kind === "status") {
      input = document.createElement("select");
      (META.statuses || []).forEach((s) => { const op = document.createElement("option"); op.textContent = s; op.selected = s === cur; input.appendChild(op); });
    } else {
      input = document.createElement("input");
      input.type = o.kind === "date" ? "date" : "text";
      input.value = initial !== undefined ? initial : (o.kind === "money" && cur !== "" ? String(Number(cur) / 100) : cur);
      if (o.kind === "money" || o.kind === "int") { input.inputMode = "decimal"; input.placeholder = o.kind === "money" ? "$0" : "0"; }
      if (o.kind === "products") input.placeholder = "consulting, credentialing, rcm";
    }
    editing = { td, k, id: r.id, old: String(cur) };
    td.classList.add("editing");
    td.innerHTML = ""; td.appendChild(input); input.focus();
    if (input.select && initial === undefined) input.select();
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); commit(input.value, "down"); }
      else if (e.key === "Escape") { e.preventDefault(); cancel(); }
      else if (e.key === "Tab") { e.preventDefault(); commit(input.value, e.shiftKey ? "left" : "right"); }
    });
    input.addEventListener("blur", () => { if (editing && editing.td === td) commit(input.value, null); });
    if (input.tagName === "SELECT") input.addEventListener("change", () => commit(input.value, null));
  }
  function cancel() {
    if (!editing) return;
    const { td, id, k } = editing; editing = null;
    td.classList.remove("editing"); td.innerHTML = `<span class="cv">${show(rowOf(id)[k], COLS.find((c) => c[0] === k))}</span>`; select(td);
  }
  async function commit(value, move) {
    if (!editing) return;
    const { td, id, k, old } = editing; editing = null;
    td.classList.remove("editing");
    const r = rowOf(id);
    const o0 = ((COLS.find((x) => x[0] === k) || [])[2]) || {};
    td.innerHTML = `<span class="cv">${esc(value)}</span>`;
    if (String(value) !== (o0.kind === "money" && old !== "" ? String(Number(old) / 100) : old)) {
      td.classList.add("saving");
      try {
        const d = await api("PATCH", `/projects/${id}`, { fields: { [k]: value }, if_updated_at: r.updated_at });
        Object.assign(r, d); toast("Saved");
      } catch (e) {
        toast(e.message); td.classList.add("err");
        if (e.status === 409) { await load(); return; }
      } finally { td.classList.remove("saving"); }
      const tr = td.parentElement;
      COLS.forEach((c) => { const x = tr.querySelector(`td[data-k="${c[0]}"]`); if (x && x !== td || (x === td && !x.classList.contains("err"))) x.innerHTML = `<span class="cv">${show(r[c[0]], c, r)}</span>`; });
    } else {
      td.innerHTML = `<span class="cv">${show(r[k], COLS.find((c) => c[0] === k), r)}</span>`;
    }
    select(td);
    if (move) moveSel(move);
  }
  function moveSel(dir) {
    if (!sel) return;
    const td = cell(sel.id, sel.k); if (!td) return;
    let n = null;
    if (dir === "right") n = td.nextElementSibling; else if (dir === "left") n = td.previousElementSibling;
    else { const tr = dir === "down" ? td.parentElement.nextElementSibling : td.parentElement.previousElementSibling; if (tr) n = tr.querySelector(`td[data-k="${sel.k}"]`); }
    if (n && n.dataset.k) select(n);
  }
  $("#gbody").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (b && b.dataset.del) return del(+b.dataset.del);
    if (b && b.dataset.open) return openPanel(+b.dataset.open);
    const td = e.target.closest("td[data-k]");
    if (td && !td.classList.contains("editing")) select(td);
  });
  $("#gbody").addEventListener("dblclick", (e) => { const td = e.target.closest("td[data-k]"); if (td) startEdit(td); });
  document.addEventListener("keydown", (e) => {
    if (editing || !sel || e.target.closest("input,select,textarea") || !$("#settings").classList.contains("hidden")) return;
    const td = cell(sel.id, sel.k); if (!td) return;
    const keys = { ArrowRight: "right", ArrowLeft: "left", ArrowDown: "down", ArrowUp: "up", Tab: e.shiftKey ? "left" : "right" };
    if (keys[e.key]) { e.preventDefault(); return moveSel(keys[e.key]); }
    if (e.key === "Enter" || e.key === "F2") { e.preventDefault(); return startEdit(td); }
    if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !td.classList.contains("ro")) { e.preventDefault(); startEdit(td, e.key); }
  });
  $("#ghead").addEventListener("click", (e) => {
    const th = e.target.closest("th[data-sort]"); if (!th) return;
    const k = th.dataset.sort; if (sortKey === k) sortDir = -sortDir; else { sortKey = k; sortDir = 1; }
    paint();
  });
  ["#q", "#f-status", "#f-product", "#f-tier", "#f-test"].forEach((s) => $(s).addEventListener("input", paint));

  // ---------------------------------------------------------------- add / delete
  $("#add").addEventListener("click", async () => {
    const name = prompt("Practice name for the new project row:");
    if (!name || !name.trim()) return;
    try { const d = await api("POST", "/projects", { fields: { practice_name: name.trim() } }); ROWS.unshift(d); paint(); const td = cell(d.id, "products"); if (td) { select(td); startEdit(td); } toast("Row added"); }
    catch (e) { toast(e.message); }
  });
  async function del(id) {
    const r = rowOf(id);
    if (!r || !confirm(`Delete project ${r.project_code} (${r.practice_name || ""})?\n\nThe row is hidden from the grid and kept in the change log.`)) return;
    try { await api("DELETE", `/projects/${id}?confirm=DELETE`); ROWS = ROWS.filter((x) => x.id !== id); paint(); toast("Row deleted"); }
    catch (e) { toast(e.message); }
  }

  // ---------------------------------------------------------------- detail panel: leads, email repository, audit
  async function openPanel(id) {
    const p = $("#panel");
    p.classList.remove("hidden"); p.innerHTML = "<p>Loading…</p>";
    try {
      const d = await api("GET", `/projects/${id}`);
      const SRC = { grid: "Projects grid", email_reply: "email reply", sync: "sync" };
      const leads = Object.entries(d.leads || {}).map(([k, v]) => `<dt>${esc(LEAD_LABEL[k] || k)} Lead</dt><dd>${v.lead
        ? esc(v.lead) + (v.email && !v.lead.includes(v.email) ? ` <span class="muted">&lt;${esc(v.email)}&gt;</span>` : "")
          + (v.verified ? ' <span class="pill ok">staff</span>' : ' <span class="pill warn">unverified</span>')
          + `<div class="muted">assigned by ${esc(v.assigned_by || "n/a")}${v.source ? " via " + esc(SRC[v.source] || v.source) : ""}${v.assigned_at ? " · " + esc(fmtTs(v.assigned_at)) : ""}</div>`
        : '<span class="pill warn">not assigned</span>'}<div class="muted">owner: ${esc(v.owner_name || v.owner_email || "")}${v.owner_name ? " &lt;" + esc(v.owner_email) + "&gt;" : ""} (${esc(v.owner_role || "")})</div></dd>`).join("");
      const msgs = (d.messages || []).map((m) => `<div class="msg-item"><b>${esc(m.subject || "(no subject)")}</b><div class="meta">${esc(m.from_addr || "")} · ${esc(fmtTs(m.sent_at || m.received_at))}</div><div>${esc(m.snippet || "")}</div></div>`).join("");
      const audit = (d.audit || []).map((a) => `<div>${esc(fmtTs(a.at))} · <b>${esc(a.actor)}</b> ${esc(a.action)}${a.field ? " " + esc(a.field) : ""}${a.field ? `: "${esc(a.old_value ?? "")}" → "${esc(a.new_value ?? "")}"` : a.new_value ? " · " + esc(a.new_value) : ""}</div>`).join("");
      p.innerHTML = `<button class="close" type="button" data-close="1" aria-label="Close">×</button>
        <p class="eyebrow">${esc(d.project_code)}${d.is_test ? " · test" : ""}</p><h2>${esc(d.practice_name || "")}</h2>
        <dl><dt>Status</dt><dd>${esc(d.status)}</dd><dt>Products</dt><dd>${esc(d.products || "—")}</dd><dt>AE</dt><dd>${esc(d.ae_name || "—")} ${d.ae_email ? "&lt;" + esc(d.ae_email) + "&gt;" : ""}</dd>${leads}
          <dt>First payment</dt><dd>${esc(d.first_payment_status || "—")}</dd>
          <dt>Genesis (demo)</dt><dd>${d.genesis ? esc(d.genesis.status) + (d.genesis.last_error ? " · " + esc(d.genesis.last_error) : "") : "—"}</dd>
          <dt>QuickBooks</dt><dd>${d.quickbooks && d.quickbooks.total ? `${d.quickbooks.synced} of ${d.quickbooks.total} synced<div class="muted">${d.quickbooks.items.map((q) => esc(q.item_key) + ": " + esc(q.status) + (q.qbo_id ? " #" + esc(q.qbo_id) : "") + (q.not_before && q.status === "waiting" ? " (from " + esc(q.not_before) + ")" : "") + (q.last_error ? " - " + esc(q.last_error) : "")).join("<br>")}</div>` : "—"}</dd>
          <dt>Notifications</dt><dd>${(d.notifications || []).map((n) => esc(n.kind) + ": " + esc(n.status)).join("<br>") || "—"}</dd></dl>
        <h3>Project email repository</h3>
        ${d.cc_address ? `<p>CC <code>${esc(d.cc_address)}</code> on any email about this project.</p>` : '<p class="muted">Set the project email inbox in Settings to give each project its own CC address.</p>'}
        ${msgs || '<p class="muted">No messages captured yet.</p>'}
        <h3>Change log</h3><div class="audit">${audit || "No changes yet."}</div>`;
    } catch (e) { p.innerHTML = `<button class="close" type="button" data-close="1">×</button><p>${esc(e.message)}</p>`; }
  }
  $("#panel").addEventListener("click", (e) => { if (e.target.dataset.close) $("#panel").classList.add("hidden"); });

  // ---------------------------------------------------------------- settings (recipients + inbox)
  $("#settings-btn").addEventListener("click", async () => {
    const m = $("#settings");
    const d = await api("GET", "/project-settings").catch((e) => { toast(e.message); return null; });
    if (!d) return;
    const keys = Object.keys(d).filter((k) => k !== "quickbooks" && k !== "mail_restricted");
    m.innerHTML = `<div class="box"><h2>Project settings</h2><p class="hint">Blank uses the env var, then the fallback (${esc(d.project_notify_default.value)}).</p>
      <table>${keys.map((k) => `<tr><td><b>${esc(d[k].label)}</b><div class="hint">${esc(d[k].env)} · now from ${esc(d[k].source)}</div></td><td>${k === "project_staff" ? `<textarea data-set="${k}" rows="4" placeholder="Name <email>, one per line">${d[k].source === "setting" ? esc(d[k].value) : ""}</textarea>` : `<input data-set="${k}" type="${k.endsWith("_name") ? "text" : "email"}" value="${d[k].source === "setting" ? esc(d[k].value) : ""}" placeholder="${esc(d[k].value)}">`}</td></tr>`).join("")}
      <tr><td><b>QuickBooks</b></td><td>Not connected. Actions are queued only.</td></tr></table>
      <div class="btn-row"><button class="btn btn-primary btn-small" type="button" data-save="1">Save</button><button class="btn btn-ghost btn-small" type="button" data-close="1">Close</button></div></div>`;
    m.classList.remove("hidden");
  });
  $("#settings").addEventListener("click", async (e) => {
    if (e.target.dataset.close || e.target.id === "settings") return $("#settings").classList.add("hidden");
    if (e.target.dataset.save) {
      const body = {}; document.querySelectorAll("[data-set]").forEach((i) => { body[i.dataset.set] = i.value.trim(); });
      try { await api("PUT", "/project-settings", body); toast("Settings saved"); $("#settings").classList.add("hidden"); } catch (err) { toast(err.message); }
    }
  });

  // ---------------------------------------------------------------- auth
  $("#login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try { await api("POST", "/login", { password: $("#pw").value }); $("#pw").value = ""; load(); }
    catch (err) { $("#login-msg").textContent = err.message; }
  });
  $("#logout").addEventListener("click", async () => { await api("POST", "/logout").catch(() => {}); if ((await SSO).mode === "sso") { location.href = "/auth/logout"; return; } location.reload(); });
  load();
})();
