/* Credentialing Kickoff admin. Sensitive values arrive only as masks; "Reveal" fetches one value at a time (audit-logged). */
(() => {
  "use strict";
  const BAAL = { not_started: ["BAA not started", "warn"], signed: ["BAA signed by customer", "ok"], countersigned: ["BAA executed", "ok"] };
  const baaBadge = (st) => BAAL[st] ? ` <span class="pill ${BAAL[st][1]}" title="HIPAA Business Associate Agreement">${BAAL[st][0]}</span>` : "";
  const prodBadges = (s) => s.intake ? ` <span class="pill ok" title="Unified onboarding intake">${s.intake.products.map((p) => p === "rcm" ? "RCM" : p[0].toUpperCase() + p.slice(1)).join(" + ")}</span>${baaBadge(s.intake.baa)}` : "";
  const $ = (s, r = document) => r.querySelector(s);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const md = (iso) => { if (!iso) return "—"; const [y, m, d] = iso.slice(0, 10).split("-"); return `${m}-${d}-${y}`; };
  const local = (iso) => iso ? new Date(iso).toLocaleString("en-US", { timeZone: "America/Los_Angeles", dateStyle: "medium", timeStyle: "short" }) + " PT" : "—";
  let STATUSES = ["Not Started", "In Progress", "Blocked", "Complete", "N/A"];
  let ESTAT = ["Not Started", "Submitted", "In Process", "Approved", "Denied", "Closed", "N/A"];
  let current = null, tab = "tasks";

  const SSO = fetch("/auth/me", { credentials: "same-origin" }).then((r) => r.json()).catch(() => ({ mode: "password" }));   // sso = Google sign-in (default)
  async function api(method, path, body) {
    const r = await fetch(path, { method, credentials: "same-origin", headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
    const d = await r.json().catch(() => ({}));
    if (r.status === 401) { showLogin(); throw new Error(d.detail || "Please sign in."); }
    if (!r.ok) throw new Error(d.detail || "Something went wrong.");
    return d;
  }
  function showLogin() { SSO.then((m) => { if (m.mode === "sso") { location.href = "/auth/google/login?next=" + encodeURIComponent(location.pathname); return; } $("#login").classList.remove("hidden"); $("#dash").classList.add("hidden"); $("#logout").classList.add("hidden"); }); }
  async function showDash(me) {
    if (me?.task_statuses) { STATUSES = me.task_statuses; ESTAT = me.enrollment_statuses; }
    $("#login").classList.add("hidden"); $("#dash").classList.remove("hidden"); $("#logout").classList.remove("hidden");
    loadList(); loadSettings();
    api("GET", "/cred/api/admin/customers").then((d) => {
      $("#i-cust").insertAdjacentHTML("beforeend", d.customers.map((c) => `<option value="${c.id}">${esc(c.practice_name)} (#${c.id})</option>`).join(""));
    }).catch(() => {});
  }
  function genesisSection(g) {
    if (!g) return "";
    const bad = g.status === "failed";
    const rows = [["Status", `<span class="pill ${g.status === "done" ? "ok" : bad ? "bad" : "warn"}">${esc(g.label)}</span>`],
      ["Attempts", g.status === "none" ? "—" : `${g.attempts || 0} of ${g.max_attempts}`],
      ["Queued", local(g.queued_at)], ["Synced", local(g.done_at)],
      ["Next attempt", g.status === "pending" ? local(g.next_attempt_at) : "—"],
      ["Last error", g.last_error ? esc(g.last_error) : "—"],
      ["Genesis project id", g.project_id ? esc(g.project_id) + (g.adopted_existing ? " (existing project with this name was reused)" : "") : "—"],
      ["Genesis group id", g.group_id ? esc(g.group_id) : "—"]];
    const canRetry = g.status === "failed" || g.status === "pending" || g.status === "done";
    return `<div class="review-sec"><h3>Genesis sync</h3>${bad ? '<div class="risk-banner">Genesis sync failed after all attempts. Fix the cause (see last error), then press Retry.</div>' : ""}
      <dl class="kv">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join("")}</dl>
      ${g.status !== "none" && canRetry ? '<div class="btn-row"><button class="btn btn-ghost btn-small" data-act="genesis-retry" type="button">Retry Genesis sync now</button></div>' : ""}
      ${!g.configured ? '<p class="muted">GENESIS_API_BASE / GENESIS_API_TOKEN are not set on this server, so nothing is sent.</p>' : ""}</div>`;
  }
  async function loadList() {
    const d = await api("GET", "/cred/api/admin/submissions");
    api("GET", "/cred/api/admin/genesis").then((g) => {
      const el = $("#genesis-alert");
      if (el) el.innerHTML = g.alerts && g.alerts.length ? `<div class="risk-banner">Genesis sync failed for ${g.alerts.length} deal(s): ${g.alerts.map((a) => esc(a.practice_name || "deal " + a.deal_id)).join(", ")}. Open each one's Deal &amp; phases tab to see the error and retry.</div>` : "";
    }).catch(() => {});
    $("#list").innerHTML = d.submissions.length ? `<table class="inv"><thead><tr><th>#</th><th>Practice</th><th>Status</th><th>Completeness</th><th>Target Date for Practice to Start</th><th>Tasks</th><th>Enrollments approved</th><th>Customer / deal</th><th>Updated</th><th></th></tr></thead><tbody>${d.submissions.map((s) => `
      <tr><td>${s.id}</td><td><b>${esc(s.practice || "(not entered yet)")}</b>${s.is_test ? '<span class="test-flag">TEST</span>' : ""}${prodBadges(s)}<br><span class="muted">${esc(s.contact)} · ${esc(s.source)}${s.edit_count ? ` · edited ${s.edit_count}×` : ""}</span></td>
      <td><span class="status ${s.status}">${esc(s.status)}</span></td>
      <td><div class="meter"><span data-w="${s.completeness_pct}"></span></div>${s.completeness_pct}%</td>
      <td>${md(s.opening_date)}${s.opening_risk ? `<br><span class="pill bad">risk · all effective ${md(s.earliest_all_effective)}</span>` : ""}</td>
      <td>${s.tasks_total ? `${s.tasks_done}/${s.tasks_total}` : "—"}</td><td>${s.enrollments_total ? `${s.enrollments_approved}/${s.enrollments_total}` : "—"}</td>
      <td>${s.customer_link ? esc(s.customer_link.customer_practice_name || "") + (s.customer_link.customer_id ? ` (#${s.customer_link.customer_id})` : "") + (s.customer_link.deal_id ? `<br><span class="muted">deal ${s.customer_link.deal_id}</span>` : "") : "—"}</td>
      <td>${local(s.updated_at)}</td><td><button class="btn btn-ghost btn-small" data-open="${s.id}" type="button">Open</button></td></tr>`).join("")}</tbody></table>` : '<p class="muted">No forms yet.</p>';
    $("#list").querySelectorAll(".meter>span").forEach((el) => { el.style.width = el.dataset.w + "%"; });
  }
  async function loadSettings() {
    const d = await api("GET", "/cred/api/admin/settings").catch(() => null); if (!d) return;
    if (!$("#settings")) $("#list").insertAdjacentHTML("beforebegin", '<div id="settings" class="settings-bar"></div>');
    $("#settings").innerHTML = d.baa_enabled ? `<label class="check"><input type="checkbox" id="baa-required" ${d.baa_required ? "checked" : ""}> Require a signed HIPAA Business Associate Agreement before customers can submit their onboarding form</label> <span class="muted">(BAA template ${esc((d.baa_template_version || "").slice(0, 12))})</span>`
      : '<span class="muted">No BAA template is loaded, so the Business Associate Agreement section is hidden.</span>';
  }
  async function openDetail(id) { current = await api("GET", `/cred/api/admin/submissions/${id}`); renderDetail(); }

  function payerRecAdmin(py) {
    const rec = py.recommendation || {}, rows = rec.results || [];
    const mode = py.mode === "analyze" ? "Analyze top payers (Make Recommendations)" : py.mode === "know" ? "Customer knew which payers they wanted" : "Not answered";
    let h = `<h4>Payer selection method</h4><p>${esc(mode)}</p>`;
    if (!rows.length) return h;
    const inp = rec.inputs || {};
    h += `<p class="muted">Analysis ${esc(rec.generated_at || "")} · ${esc(inp.county || "")}, ${esc(inp.state || "")} (FIPS ${esc(inp.county_fips || "")}, ZIP ${esc(inp.zip || "")}) · specialty: ${esc(inp.specialty || "—")} · profile: ${esc(inp.profile_label || "")} · top ${esc(String(inp.n || rows.length))} of ${esc(String(rec.candidates_considered || ""))} considered</p>`;
    h += `<table class="tbl"><thead><tr><th>#</th><th>Payer</th><th>Type</th><th>Covered lives</th><th>Source</th><th>Reason</th></tr></thead><tbody>${rows.map((r) => `<tr><td>${r.rank}</td><td>${esc(r.name)}</td><td>${esc(r.type)}</td><td>${Number(r.lives).toLocaleString()}${r.estimate ? " (estimate)" : ""}</td><td>${esc(r.source)} (${esc(r.year)})${r.estimate ? `<div class="muted">${esc(r.basis)}</div>` : ""}</td><td>${esc(r.reason)}</td></tr>`).join("")}</tbody></table>`;
    return h;
  }
  const kv = (rows) => `<dl class="kv">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v && v.__html ? v.__html : esc(v || "—")}</dd>`).join("")}</dl>`;
  const secureCell = (path) => { const m = current.masks[path]; return { __html: m ? `<span data-revealed="${esc(path)}">${esc(m)}</span><button class="btn-link reveal" type="button" data-reveal="${esc(path)}">Reveal (logged)</button>` : "—" }; };
  function fmtMatched(sel, recs) {
    const list = Array.isArray(sel) ? sel.map(String) : [];
    if (!list.length) return "—";
    if (list.length === 1 && list[0] === "none") return "None of these are mine";
    const by = Object.fromEntries((recs || []).map((r) => [String(r.npi), r]));
    return list.map((n) => {
      const r = by[n] || {};
      return "NPI " + n + (r.name ? " (" + r.name + (r.address ? ", " + r.address : "") + ")" : r.address ? " (" + r.address + ")" : "");
    }).join("; ");
  }

  function npiReviewLine(r) {
    if (!r || !r.found) return "";
    const f = r.found, addr = [f.street1, f.street2, [f.city, f.state, f.zip].filter(Boolean).join(" ")].filter(Boolean).join(", ");
    const snap = [f.name || [f.first, f.last].filter(Boolean).join(" "), addr, f.phone].filter(Boolean).join(" · ");
    if (r.correct === "Y") return "Yes — matches the NPI Registry: " + snap;
    if (r.correct === "N") {
      const e = r.entered || {}, entered = [e.name || [e.first, e.last].filter(Boolean).join(" "), e.street1, e.city, e.state, e.zip, e.phone].filter(Boolean).join(", ");
      return "No — does not match the NPI Registry (" + snap + ")." + (entered ? " Entered: " + entered + "." : "") + (r.note ? " Note: " + r.note : "");
    }
    return "Not yet confirmed";
  }
  function fmtNpiReview(a) {
    const lines = [];
    const g = a && a.npi_review && a.npi_review.group;
    if (g && g.found) lines.push(["Group NPI registry", npiReviewLine(g)]);
    const provs = (a && a.npi_review && a.npi_review.providers) || [];
    (Array.isArray(provs) ? provs : []).forEach((r, i) => { if (r && r.found) lines.push([`Provider ${i + 1} NPI registry`, npiReviewLine(r)]); });
    return lines;
  }
  function fmtLocations(sel, other, locs) {
    const list = Array.isArray(sel) ? sel.map(String) : [];
    if (!list.length && !other) return "—";
    const by = Object.fromEntries((locs || []).map((l) => [String(l.id), l]));
    const out = list.filter((x) => by[x]).map((x) => by[x].address);
    if (list.includes("other") || other) out.push("Other / additional location: " + (other || "(details not entered yet)"));
    return out.join("; ") || "—";
  }

  function renderDetail() {
    const d = current, s = d.summary, a = d.answers, Lb = (v) => d.labels[v] || v || "—";
    const discSummary = (p) => {
      const qs = d.disclosures || [], ans = p.disclosures || {}, yes = qs.filter((q) => ans[q.key] === "Y"), done = qs.filter((q) => ans[q.key]).length;
      if (!qs.length) return "—";
      const head = done < qs.length ? `${done}/${qs.length} answered` : yes.length ? `${yes.length} answered Yes` : `All ${qs.length} answered No`;
      return yes.length ? `${head}: ${yes.map((q) => q.key.replace(/_/g, " ")).join(", ")}${p.disclosure_explain ? " · " + p.disclosure_explain : ""}` : head;
    };
    const tasks = d.tasks, inf = d.info_needed;
    const open = tasks.filter((t) => !["Complete", "N/A"].includes(t.status)).length;
    const cust = tasks.filter((t) => t.owner_role === "Customer" && !["Complete", "N/A"].includes(t.status)).length;
    let html = `<div class="toolbar"><h2 class="grow">#${s.id} · ${esc(s.practice || "(no name yet)")}</h2>${s.is_test ? '<span class="test-flag">TEST</span>' : ""}${prodBadges(s)}<span class="status ${s.status}">${esc(s.status)}</span><span class="spacer"></span>
      ${s.status === "submitted" ? '<button class="btn btn-teal btn-small" data-act="verify" type="button">Mark verified (CRED-01)</button>' : ""}
      ${["submitted", "verified"].includes(s.status) ? '<button class="btn btn-ghost btn-small" data-act="reopen" type="button">Reopen for customer edits</button><button class="btn btn-ghost btn-small" data-act="regen" type="button">Regenerate tasks</button>' : ""}
      <button class="btn btn-ghost btn-small" data-act="npi" type="button">Run NPI checks</button>
      <a class="btn btn-ghost btn-small" href="/cred/api/admin/submissions/${s.id}/tasks.xlsx">Tasks XLSX</a><a class="btn btn-ghost btn-small" href="/cred/api/admin/submissions/${s.id}/submission.xlsx">Full XLSX</a>
      ${s.is_test ? '<button class="btn btn-ghost btn-small" data-act="delete" type="button">Delete (test)</button>' : ""}</div>
      <p class="muted">Customer link: <code>${esc(s.link)}</code> · submitted ${local(s.submitted_at)} · completeness ${s.completeness_pct}%${s.edit_count ? ` · edited after submit ${s.edit_count}×` : ""}</p>`;
    if (s.opening_risk) html += `<div class="risk-banner">⚠️ Opening-date risk: practice opens ${md(s.opening_date)}, all enrollments expected effective ${md(s.earliest_all_effective)}. See task CRED-00.</div>`;
    html += `<div class="kpis"><div class="kpi"><b>${tasks.length}</b><span>tasks</span></div><div class="kpi"><b>${open}</b><span>open</span></div><div class="kpi"><b>${cust}</b><span>waiting on customer</span></div>
      <div class="kpi"><b>${inf.total}</b><span>info still needed</span></div><div class="kpi"><b>${s.enrollments_approved}/${s.enrollments_total}</b><span>enrollments approved</span></div><div class="kpi"><b>${md(s.earliest_all_effective)}</b><span>all effective (plan)</span></div></div>`;
    if (d.intake && !d.intake.products.includes("credentialing")) html += `<div class="risk-banner">This deal did not buy Credentialing. This record is the deal's unified onboarding intake (identity and ${esc(d.intake.products_phrase)}); credentialing tasks are not generated. See <b>Deal &amp; phases</b>.</div>`;
    if (!d.intake && (tab === "deal" || tab === "baa")) tab = "tasks";
    const tabs = [...(d.intake ? [["deal", "Deal & phases"]] : []), ...(d.intake && d.intake.baa.enabled ? [["baa", `BAA · ${(BAAL[d.intake.baa.status] || [d.intake.baa.status_label])[0].replace("BAA ", "")}`]] : []), ["tasks", "Task list"], ["info", `Info still needed (${inf.total})`], ["matrix", "Enrollment matrix"], ["answers", "Answers"], ["checks", "Uploads & NPI"], ["notes", "Notes & scope"], ["changes", `Change history (${d.changes.length})`], ["link", "Customer link"], ["billing", "Recap & payments"], ["audit", "Audit"]];
    html += `<div class="tabs" role="tablist">${tabs.map(([k, l]) => `<button role="tab" aria-selected="${tab === k}" data-tab="${k}" type="button">${l}</button>`).join("")}</div>`;
    if (tab === "deal" && d.intake) {
      const it = d.intake, r = it.rcm;
      const ms = it.milestone || {};
      const pay = ms.payment || {};
      const yn = (v, at) => v ? `Yes${at ? " · " + local(at) : ""}` : "No";
      html += `<div class="review-sec"><h3>Official customer milestone</h3>${kv([
        ["Purchase confirmed", ms.purchase_flagged ? `Flagged (does not block)${ms.purchase_flagged_at ? " · " + local(ms.purchase_flagged_at) : ""}` : yn(ms.purchase_confirmed, ms.purchase_confirmed_at)],
        ["Identity basics", ms.identity_basics ? "Complete" : (ms.identity_basics_missing && ms.identity_basics_missing.length ? "Still needed: " + ms.identity_basics_missing.join(", ") : "Incomplete")],
        ["First payment", (pay.label || "—") + (pay.at ? " · " + local(pay.at) : "")],
        ["Customer confirmed", yn(ms.customer_confirmed, ms.customer_confirmed_at)],
        ["Gate ready", ms.gate_ready ? "Yes — waiting for box sync to create/link the customer & project" : "Not yet"],
      ])}</div>
        ${genesisSection(it.genesis)}
        <div class="review-sec"><h3>One managed project: ${esc(it.products_phrase)}</h3>${kv([["Products (phase order)", it.products.join(" → ")], ["Deal id", it.deal_id || "—"], ["Intake status", it.status], ["Identity verified", local(it.identity_verified_at)], ["Submitted", local(it.submitted_at)], ["Built from older forms", it.migrated_from ? Object.entries(it.migrated_from).filter(([k]) => ["cred", "rcm"].includes(k)).map(([k, v]) => `${k} #${v}`).join(", ") : "—"]])}
        <div class="tablewrap"><table class="tasks"><thead><tr><th>#</th><th>Phase</th><th>Status</th><th>Data complete</th></tr></thead><tbody>${it.phases.map((p, i) => `<tr><td>${i + 1}</td><td>${esc(p.phase === "rcm" ? "RCM (billing)" : p.phase[0].toUpperCase() + p.phase.slice(1))}</td><td>${esc(p.status)}</td><td>${local(p.data_complete_at)}</td></tr>`).join("")}</tbody></table></div>
        <p class="muted">Sections shown to the customer: ${it.sections.map((x) => esc(x.title)).join(" · ")}</p></div>`;
      if (r) html += `<div class="review-sec"><h3>RCM (billing) phase</h3>${kv([["RCM record", `#${r.id} · ${r.status} · ${r.completeness_pct}%`], ["Go-live", md(r.go_live_date)], ["TIN on RCM record", r.tin_on_file ? "Yes (encrypted)" : "No"], ["Treats Medicare", Lb(r.answers.group.treats_medicare)], ["Bills under", r.answers.group.billing_npi_mode || "—"], ["Clearinghouse", r.answers.systems.clearinghouse_name || Lb(r.answers.systems.uses_clearinghouse)], ["Objectives", (r.answers.billing.objectives || []).filter(Boolean).join("; ")], ["In network today", r.answers.payers.in_network_text]])}
        <p class="muted">${r.tasks.length} RCM tasks · RCM admin record #${r.id} (<a href="/rcm/admin">/rcm/admin</a>) has the RCM task list.</p></div>`;
      if (it.consulting) html += `<div class="review-sec"><h3>Consulting phase</h3>${kv([["Focus", it.consulting.focus], ["Great outcome", it.consulting.goals], ["Challenges", it.consulting.challenges], ["Timeline", it.consulting.timeline], ["Stakeholders", it.consulting.stakeholders], ["Notes", it.consulting.notes]])}</div>`;
    } else if (tab === "baa" && d.intake) {
      const b = d.intake.baa, r = b.record, base = `/cred/api/admin/submissions/${s.id}/baa.pdf`;
      html += `<div class="review-sec"><h3>HIPAA Business Associate Agreement · ${esc(b.status_label)}</h3>${kv([
        ["Status", b.status_label], ["Required before submit", b.required ? "Yes (admin setting)" : "No (admin setting)"],
        ["Covered Entity", r ? `${r.ce_name} · ${r.ce_address}` : "—"], ["Agreement date (customer signed)", r ? r.agreement_date : "—"],
        ["Signed by", r ? `${r.signer_name}, ${r.signer_title}` : "—"], ["Signer email / phone", r ? `${r.signer_email} · ${r.signer_phone}` : "—"],
        ["Signed at", r ? local(r.signed_at) : "—"], ["IP address", r ? r.signed_ip : "—"], ["Browser", r ? r.signed_ua : "—"],
        ["Typed signature", r ? r.typed_signature : "—"], ["Drawn signature", r ? (r.drawn ? "Yes" : "No") : "—"],
        ["Document SHA-256", r ? r.doc_sha256 : "—"], ["Signature record SHA-256", r ? r.record_sha256 : "—"],
        ["Countersigned", r && r.countersigned ? `${r.cs_name}, ${r.cs_title} · dated ${md(r.cs_date)} · recorded ${local(r.cs_at)}` : "—"]])}
        <div class="btn-row">${r && r.has_signed_pdf ? `<a class="btn btn-ghost btn-small" href="${base}?which=signed">Signed PDF</a>` : ""}${r && r.has_executed_pdf ? `<a class="btn btn-teal btn-small" href="${base}?which=executed">Fully executed PDF</a>` : ""}
        ${r && b.is_test ? '<button class="btn btn-ghost btn-small" data-act="baa-reset" type="button">Reset BAA (test only)</button>' : ""}</div></div>`;
      if (r && !r.countersigned) html += `<div class="review-sec"><h3>Countersign for Continuant Healthcare Solutions</h3>
        <div class="row-3"><div class="field"><label for="cs-name">Name</label><input id="cs-name" value="Samuel Mosier"></div><div class="field"><label for="cs-title">Title</label><input id="cs-title" value="Corporate Contracts Manager"></div><div class="field"><label for="cs-date">Date</label><input id="cs-date" type="date" value="${new Date().toLocaleDateString("en-CA", { timeZone: "America/Los_Angeles" })}"></div></div>
        <div class="btn-row"><button class="btn btn-teal" data-act="baa-cs" type="button">Countersign &amp; generate the fully executed PDF</button></div>
        <p class="muted">This records the name, title and date above, the time and your IP address, and regenerates the PDF with both signatures.</p></div>`;
      if (!r) html += `<p class="muted">The customer has not signed yet. The BAA is section ${esc(String((d.intake.sections.findIndex((x) => x.id === 15)) + 1))} of their onboarding form.</p>`;
      if (b.history.length > 1 || (b.history[0] && b.history[0].status === "voided")) html += `<p class="muted">History: ${b.history.map((h) => `#${h.id} ${esc(h.status)}${h.signer_name ? " · " + esc(h.signer_name) : ""}${h.voided_at ? " · voided " + local(h.voided_at) : ""}`).join("; ")}</p>`;
    } else if (tab === "tasks") {
      if (!tasks.length) html += `<p class="muted">The task list is generated when the customer submits the form.</p>`;
      else {
        let ms = "";
        html += `<div class="tablewrap"><table class="tasks"><thead><tr><th>ID</th><th>Task</th><th>Owner</th><th>Named owner</th><th>Depends on</th><th>BD</th><th>Start</th><th>Due</th><th>Status</th></tr></thead><tbody>`;
        for (const t of tasks) {
          if (t.milestone + t.phase !== ms) { ms = t.milestone + t.phase; html += `<tr class="ms"><td colspan="9">${esc(t.milestone)} · ${esc(t.phase)}</td></tr>`; }
          html += `<tr class="${t.task_code === "CRED-00" ? "risk" : t.status === "Complete" ? "done" : ""}"><td>${esc(t.task_code)}</td>
            <td>${esc(t.title)}<div class="rule">${esc(t.rule || "")}${t.kickoff_ref ? " · kickoff " + esc(t.kickoff_ref) : ""}</div>${t.notes ? `<div class="rule">📝 ${esc(t.notes)}</div>` : ""}</td>
            <td>${esc(t.owner_role)}</td><td><input type="text" value="${esc(t.named_owner || "")}" data-owner="${t.id}" placeholder="name" aria-label="Named owner for ${esc(t.task_code)}"></td>
            <td>${esc((t.depends_on || "").split(",").join(", "))}</td><td>${t.duration_bd}</td><td>${md(t.start_date)}</td><td>${md(t.due_date)}</td>
            <td><select data-status="${t.id}" aria-label="Status for ${esc(t.task_code)}">${STATUSES.map((x) => `<option ${x === t.status ? "selected" : ""}>${x}</option>`).join("")}</select></td></tr>`;
        }
        html += `</tbody></table></div>`;
      }
    } else if (tab === "info") {
      const list = (items) => `<ul>${items.map((i) => `<li>${esc(i.message)} <span class="muted">(${esc(i.step_title ? i.step_title + " · " : "")}${esc(i.path)})</span></li>`).join("")}</ul>`;
      html += inf.count_note ? `<div class="risk-banner">${esc(inf.count_note)}</div>` : "";
      const fu = inf.followups || [];
      if (fu.length) html += `<div class="review-sec"><h3>Follow-ups recorded at submit (${fu.length})</h3>${list(fu)}</div>`;
      html += `<div class="review-sec"><h3>Still needed (required fields)</h3>${inf.total ? `<p class="muted">${inf.total} outstanding. Skipped sections: ${(inf.skipped_steps || []).join(", ") || "none"}.</p>` : '<p class="muted">Nothing outstanding.</p>'}</div>`;
      html += `<div class="review-sec"><h3>Group</h3>${inf.group.length ? list(inf.group) : '<p class="muted">Nothing outstanding.</p>'}</div>`;
      html += inf.providers.map((p) => `<div class="review-sec"><h3>Provider: ${esc(p.name)}</h3>${list(p.items)}</div>`).join("") || '<div class="review-sec"><h3>Providers</h3><p class="muted">Nothing outstanding.</p></div>';
      const cl = d.clarifications || [];
      html += `<div class="review-sec"><h3>Questions to confirm (Pending CW match)</h3>${cl.length ? `<div class="tablewrap"><table class="tasks"><thead><tr><th>Topic</th><th>Question</th><th>Shown to</th><th>Status</th><th>Answer</th></tr></thead><tbody>${cl.map((q) => `<tr><td>${esc(q.topic || "")}</td><td>${esc(q.question)}${q.context ? `<div class="rule">${esc(q.context)}</div>` : ""}</td><td>${esc(q.audience)}</td><td><span class="pill ${q.status === "answered" ? "ok" : "bad"}">${esc(q.status)}</span></td><td>${esc(q.answer || "")}</td></tr>`).join("")}</tbody></table></div>` : '<p class="muted">None.</p>'}</div>`;
      html += `<div class="review-sec"><h3>CAQH note to the Account Manager</h3>${inf.caqh_note_to_am.length ? `<ul>${inf.caqh_note_to_am.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : '<p class="muted">No CAQH follow-up needed.</p>'}</div>`;
    } else if (tab === "matrix") {
      html += d.enrollments.length ? `<div class="tablewrap"><table class="tasks matrix"><thead><tr><th>Payer</th><th>Program</th><th>Enrollee</th><th>Type</th><th>Status</th><th>Submitted</th><th>Last follow-up</th><th>Effective</th><th>Payer ID</th><th>Notes</th></tr></thead><tbody>${d.enrollments.map((e) => `
        <tr><td>${esc(e.payer_name)}</td><td>${esc(e.program)}</td><td>${esc(e.enrollee_name || e.enrollee)}</td><td>${esc(e.kind || "")}</td>
        <td class="s-${esc(e.status)}"><select data-enr="${e.id}" data-k="status">${ESTAT.map((x) => `<option ${x === e.status ? "selected" : ""}>${x}</option>`).join("")}</select></td>
        ${["submitted_date", "last_follow_up", "effective_date"].map((k) => `<td><input type="date" data-enr="${e.id}" data-k="${k}" value="${esc(e[k] || "")}"></td>`).join("")}
        <td><input type="text" data-enr="${e.id}" data-k="payer_provider_id" value="${esc(e.payer_provider_id || "")}"></td><td><input type="text" data-enr="${e.id}" data-k="notes" value="${esc(e.notes || "")}"></td></tr>`).join("")}</tbody></table></div>` : '<p class="muted">Generated with the task list when the form is submitted.</p>';
    } else if (tab === "answers") {
      const b = a.business, si = a.situation, pr = a.practice, cv = a.coverage, bk = a.banking;
      const n = +a.owners.count || 0;
      html += `<div class="review-sec"><h3>About & business</h3>${kv([["Contact", `${a.contact.name} · ${a.contact.email} · ${a.contact.phone}`], ["Situation", Lb(si.kind) + (si.other ? " · " + si.other : "")], ["Medicare / Medicaid / CA", `${Lb(si.medicare)} / ${Lb(si.medicaid)} / ${Lb(si.california)}`], ["Legal name", b.legal_name], ["TIN / EIN", secureCell("business.tin")], ["Entity", Lb(b.entity_type)], ["DBA", b.dba_yn === "Y" ? b.dba_name : Lb(b.dba_yn)], ["Business license", `${Lb(b.license)} ${b.license_number} ${b.license_state} ${md(b.license_exp)}`], ["Specialty", b.specialty], ["Target Date for Practice to Start", md(b.opening_date)], ["Group NPI", b.npi_status === "have" ? b.type2_npi : Lb(b.npi_status)], ...fmtNpiReview(a), ["Matched public records", fmtMatched(a.matched_records_selected, d.matched_records)], ["Practice locations confirmed", fmtLocations(a.practice_locations_selected, a.practice_locations_other, d.matched_locations)], ["EHR", b.ehr], ["Billing", b.billing_agency]])}</div>
        <div class="review-sec"><h3>Owners & officials</h3>${a.owners.list.slice(0, n).map((o, i) => kv([[`Owner ${i + 1}`, `${o.name} · ${o.title} · ${o.pct}%`], ["DOB", secureCell(`owners.${o.uid}.dob`)], ["SSN", secureCell(`owners.${o.uid}.ssn`)], ["Born", `${o.birth_city}, ${o.birth_state} ${o.birth_country}`], ["Home street", secureCell(`owners.${o.uid}.home_street`)], ["Home city", `${o.home_city}, ${o.home_state} ${o.home_zip}`]])).join("")}
          ${kv([["Authorized signer", /^\d+$/.test(a.signer.mode || "") ? `Owner ${+a.signer.mode + 1}` : `${a.signer.name} · ${a.signer.title} · ${a.signer.email} · ${a.signer.phone}`], ["Office manager", `${a.office_manager.name} · ${a.office_manager.email} · ${a.office_manager.phone}`]])}</div>
        <div class="review-sec"><h3>Practice & locations</h3>${kv([["Phone / fax / email", `${pr.phone} / ${pr.fax} / ${pr.email}`], ["Website", pr.website], ["Patient limits", pr.patient_limits], ["Mailing", pr.mailing_same === "Y" ? "Same as primary" : `${pr.mailing.street1}, ${pr.mailing.city}, ${pr.mailing.state} ${pr.mailing.zip}`], ["Remittance", pr.remit_mode === "other" ? `${pr.remit.street1}, ${pr.remit.city}, ${pr.remit.state} ${pr.remit.zip}` : Lb(pr.remit_mode)], ...a.locations.map((l, i) => [`Location ${i + 1}`, `${l.name ? l.name + " · " : ""}${l.street1} ${l.street2}, ${l.city}, ${l.state} ${l.zip} (${l.county}) · lease ${l.landlord || "?"} ${md(l.lease_start)}–${md(l.lease_end)}`])])}</div>
        <div class="review-sec"><h3>Insurance & banking</h3>${kv([["CLIA", `${Lb(cv.clia)} ${cv.clia_number}`], ["General liability", `${Lb(cv.gl)} ${cv.gl_carrier} ${cv.gl_policy} exp ${md(cv.gl_exp)}`], ["Workers' comp", `${Lb(cv.wc)} ${cv.wc_carrier} ${cv.wc_policy} exp ${md(cv.wc_exp)}`], ["Bank", `${bk.bank_name} · ${bk.account_name} · ${Lb(bk.account_type)}`], ["Routing", secureCell("banking.routing")], ["Account", secureCell("banking.account")]])}</div>
        <div class="review-sec"><h3>Providers (${a.providers.list.length})</h3>${a.providers.list.map((p, i) => kv([[`Provider ${i + 1}`, `${p.first} ${p.last}, ${p.credentials} · NPI ${p.npi} · ${p.specialty}`], ["DOB", secureCell(`providers.${p.uid}.dob`)], ["SSN", secureCell(`providers.${p.uid}.ssn`)], ["Licenses", p.licenses.map((x) => `${x.state} ${x.number} exp ${md(x.exp)}`).join("; ")], ["DEA / board", `${p.dea_yn === "Y" ? p.dea_number + " exp " + md(p.dea_exp) : Lb(p.dea_yn)} / ${p.board === "Y" ? p.board_name : Lb(p.board)}`], ["CAQH", `${Lb(p.caqh_status)} ${p.caqh_id} · Continuant Healthcare Solutions access ${Lb(p.caqh_access)}${p.caqh_login_holder ? " · holder " + p.caqh_login_holder : ""}`], ["Medicare", `PTAN ${p.medicare_ptan || "—"} · PECOS access ${Lb(p.pecos_access)}`], ["Malpractice", `${p.mal_carrier} ${p.mal_policy} ${p.mal_limits} exp ${md(p.mal_exp)}`], ["Education / gaps", `${p.education} · gaps: ${p.gaps}`], ["Gender / midlevel", `${Lb(p.gender)} · midlevel ${Lb(p.midlevel)}${p.supervising_physician ? " · supervising " + p.supervising_physician : ""}`], ["Born", [p.birth_city, p.birth_state, p.birth_country].filter(Boolean).join(", ") || "—"], ["Home street", secureCell(`providers.${p.uid}.home_street`)], ["Home city", `${p.home_city || ""}, ${p.home_state || ""} ${p.home_zip || ""}`], ["Locations seen", Lb(p.practice_locations) + (p.practice_locations_detail ? " · " + p.practice_locations_detail : "")], ["State CDS", p.cds_yn === "Y" ? `${p.cds_number} ${p.cds_state} exp ${md(p.cds_exp)}` : Lb(p.cds_yn)], ["Covering physician", p.covering_yn === "Y" ? p.covering_name : Lb(p.covering_yn)], ["Hospital privileges", p.hospitals || "—"], ["Attestation", discSummary(p)]])).join("")}</div>
        <div class="review-sec"><h3>Payers (${d.payers.length})</h3>${kv(d.payers.map((p) => [p.payer_name, `${p.program} · ${p.payer_group || ""} · in network: ${Lb(p.in_network)}${p.stedi_payer_id ? " · " + p.stedi_payer_id : ""}`]))}${payerRecAdmin(((d.answers || {}).payers) || {})}</div>`;
    } else if (tab === "checks") {
      html += `<h3>NPPES checks</h3>${d.npi_checks.length ? `<table class="tasks"><thead><tr><th>NPI</th><th>Used for</th><th>Result</th><th>NPPES name</th><th>Type</th><th>Taxonomy</th><th>Checked</th></tr></thead><tbody>${d.npi_checks.map((x) => `<tr><td>${esc(x.npi)}</td><td>${esc(x.used_for)}</td><td><span class="pill ${x.result === "found" ? "ok" : "bad"}">${esc(x.result)}</span></td><td>${esc(x.nppes_name)}</td><td>${esc(x.enumeration_type)}</td><td>${esc(x.taxonomy)}</td><td>${local(x.checked_at)}</td></tr>`).join("")}</tbody></table>` : '<p class="muted">Not run yet.</p>'}
        <h3 class="mt">Uploads (encrypted at rest)</h3>${d.uploads.length ? `<ul>${d.uploads.map((u) => `<li><b>${esc(u.kind)}${u.ref ? " · " + esc(u.ref) : ""}</b>: <a href="/cred/api/admin/submissions/${s.id}/uploads/${u.id}">${esc(u.name)}</a> (${Math.round(u.size / 1024)} KB)</li>`).join("")}</ul>` : '<p class="muted">None.</p>'}`;
    } else if (tab === "notes") {
      const sc = d.scope;
      html += `<div class="review-sec"><h3>Scope (internal)</h3><div class="scope-grid">
        <div class="field"><label for="sc-rg">Rec Grp (enroll the group)</label><select id="sc-rg"><option value="" ${sc.rec_group === null ? "selected" : ""}>Auto (from situation)</option><option value="Y" ${sc.rec_group === true ? "selected" : ""}>Yes</option><option value="N" ${sc.rec_group === false ? "selected" : ""}>No</option></select></div>
        <div class="field"><label for="sc-rp">Rec Prov (providers in scope)</label><input id="sc-rp" type="number" min="0" value="${esc(sc.rec_providers ?? "")}"></div>
        <div class="field"><label for="sc-pe">Providers expected (deal)</label><input id="sc-pe" type="number" min="0" value="${esc(sc.providers_expected ?? "")}"></div>
        <div class="field"><label for="sc-pt">Payer target count</label><input id="sc-pt" type="number" min="0" value="${esc(sc.payer_target_count ?? "")}"></div>
        <div class="field"><label for="sc-ex">Excluded programs</label><input id="sc-ex" type="text" placeholder="e.g. medicaid" value="${esc(sc.excluded_programs)}"></div>
        <div class="field"><label for="sc-am">Account manager</label><input id="sc-am" type="text" value="${esc(sc.account_manager)}"></div></div>
        <div class="field"><label for="sc-nar">Narrative</label><textarea id="sc-nar" maxlength="4000">${esc(sc.narrative)}</textarea></div>
        <label class="inline"><input type="checkbox" id="sc-rcm" ${sc.rcm_also_sold ? "checked" : ""}> RCM also sold (adds the RCM hand-off task)</label>
        <div class="btn-row"><button class="btn btn-primary btn-small" data-act="scope" type="button">Save scope${s.status !== "draft" ? " & regenerate tasks" : ""}</button></div></div>
        <div class="review-sec"><h3>Notes log</h3><div class="row-lic"><div class="field"><label for="n-date">Date</label><input id="n-date" type="date"></div><div class="field"><label for="n-ini">Initials</label><input id="n-ini" maxlength="4"></div><div class="field wide"><label for="n-txt">Note</label><input id="n-txt" maxlength="2000"></div><div class="field"><label>&nbsp;</label><button class="btn btn-primary btn-small" data-act="note" type="button">Add</button></div></div>
        <ul class="notes-log">${d.notes.map((x) => `<li><b>${md(x.at)} ${esc(x.initials)}</b>: ${esc(x.note)} <button class="btn-link" type="button" data-delnote="${x.id}">delete</button></li>`).join("") || '<li class="muted">No notes yet.</li>'}</ul></div>`;
    } else if (tab === "changes") {
      html += d.changes.length ? `<table class="tasks"><thead><tr><th>Edit #</th><th>When</th><th>Field</th><th>Change</th><th>Old</th><th>New</th></tr></thead><tbody>${d.changes.map((c) => `<tr><td>${c.edit_no}</td><td>${local(c.at)}</td><td><code>${esc(c.path)}</code></td><td>${esc(c.change)}</td><td class="chg-old">${esc(c.old_value || "")}</td><td class="chg-new">${esc(c.new_value || "")}</td></tr>`).join("")}</tbody></table>` : '<p class="muted">No changes after submission.</p>';
    } else if (tab === "link") {
      const l = d.link;
      html += `<p>${l ? `Linked${l.customer_id ? ` to <b>${esc(l.customer_practice_name)}</b> (customer #${l.customer_id})` : ` (deal only: ${esc(l.customer_practice_name || "")})`}${l.deal_id ? `, deal #${l.deal_id}` : ""}${l.project_id ? `, project ${esc(l.project_id)}` : ""} · ${esc(l.match_method)}` : "Not linked to a customers.db customer or deal yet."}</p>
        <div class="row"><div class="field"><label for="lk-sel">Customer</label><select id="lk-sel"><option value="">Loading…</option></select></div><div class="field"><label for="lk-deal">HubSpot deal ID (optional)</label><input id="lk-deal" inputmode="numeric" value="${esc(l?.deal_id || "")}"></div></div>
        <div class="btn-row"><button class="btn btn-primary btn-small" data-act="link" type="button">Save link</button>${l ? '<button class="btn btn-ghost btn-small" data-act="unlink" type="button">Unlink</button>' : ""}</div>
        <p class="hint">customers.db is read-only here; the box sync writes M4/M7, checklist and notes into the customer's Credentialing project.</p>`;
      setTimeout(loadLinkOptions, 0);
    } else if (tab === "billing") {
      html += billingTab(d.billing || {});
    } else {
      html += `<table class="tasks"><thead><tr><th>When</th><th>Actor</th><th>Action</th><th>Detail</th></tr></thead><tbody>${d.audit.map((x) => `<tr><td>${local(x.at)}</td><td>${esc(x.actor)}</td><td>${esc(x.action)}</td><td>${esc(x.detail)}</td></tr>`).join("")}</tbody></table>`;
    }
    $("#detail").innerHTML = html;
    $("#detail").classList.remove("hidden");
  }
  const billingTab = (b) => window.KickoffAdmin.tab(b);
  async function loadLinkOptions() {
    const [sug, all] = await Promise.all([api("GET", `/cred/api/admin/submissions/${current.summary.id}/link-suggestions`), api("GET", "/cred/api/admin/customers")]);
    const cur = current.link?.customer_id;
    const opt = (c) => `<option value="${c.id}" ${c.id === cur ? "selected" : ""}>${esc(c.practice_name)} (#${c.id})</option>`;
    $("#lk-sel").innerHTML = `<option value="">No customer (deal only)</option>${sug.suggestions.length ? `<optgroup label="Suggested">${sug.suggestions.map(opt).join("")}</optgroup>` : ""}<optgroup label="All customers">${all.customers.map(opt).join("")}</optgroup>`;
  }
  async function patchTask(id, body) {
    const t = await api("PATCH", `/cred/api/admin/tasks/${id}`, body);
    const i = current.tasks.findIndex((x) => x.id === t.id); current.tasks[i] = t;
  }

  document.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (ev.target.id === "login-form") {
      try { await api("POST", "/cred/api/admin/login", { password: $("#pw").value }); $("#pw").value = ""; showDash(await api("GET", "/cred/api/admin/me")); }
      catch (e) { $("#login-msg").textContent = e.message; }
    }
    if (ev.target.id === "invite-form") {
      const cid = $("#i-cust").value;
      try {
        const d = await api("POST", "/cred/api/admin/invites", { practice: $("#i-pr").value, contact_name: $("#i-cn").value, contact_email: $("#i-ce").value, is_test: $("#i-test").checked, customer_id: cid ? +cid : null });
        $("#new-result").innerHTML = `<div class="resume"><b>Secure link created</b> (send it yourself; this app never emails):<br><code>${esc(d.link)}</code></div>`;
        $("#new-result").classList.remove("hidden"); ev.target.reset(); loadList();
      } catch (e) { alert(e.message); }
    }
  });
  document.addEventListener("change", async (ev) => {
    const el = ev.target;
    try {
      if (el.dataset.status) { await patchTask(+el.dataset.status, { status: el.value }); renderDetail(); }
      if (el.dataset.owner) await patchTask(+el.dataset.owner, { named_owner: el.value });
      if (el.id === "baa-required") { await api("PUT", "/cred/api/admin/settings", { baa_required: el.checked }); await loadSettings(); }
      if (el.dataset.enr) {
        const e = await api("PATCH", `/cred/api/admin/enrollments/${el.dataset.enr}`, { [el.dataset.k]: el.value });
        const i = current.enrollments.findIndex((x) => x.id === e.id); current.enrollments[i] = e;
        if (el.dataset.k === "status") { current.summary.enrollments_approved = current.enrollments.filter((x) => x.status === "Approved").length; renderDetail(); }
      }
    } catch (e) { alert(e.message); }
  });
  document.addEventListener("click", async (ev) => {
    const t = ev.target.closest("button"); if (!t) return;
    const id = current?.summary.id;
    try {
      if (t.dataset.open) { tab = "tasks"; await openDetail(+t.dataset.open); return $("#detail").scrollIntoView({ behavior: "smooth" }); }
      if (t.dataset.tab) { tab = t.dataset.tab; return renderDetail(); }
      if (t.dataset.reveal) {
        const r = await api("POST", `/cred/api/admin/submissions/${id}/reveal`, { path: t.dataset.reveal });
        const span = document.querySelector(`[data-revealed="${CSS.escape(t.dataset.reveal)}"]`); if (span) span.textContent = r.value;
        t.remove(); setTimeout(() => { if (span && current) span.textContent = current.masks[r.path] || ""; }, 60000); return;
      }
      if (await window.KickoffAdmin.click(t, { api, base: "/cred", id, done: async () => { tab = "billing"; await openDetail(id); loadList(); } })) return;
      if (t.dataset.markpaid) { const note = prompt("Record an offline payment (check / ACH outside Stripe). Optional note:", ""); if (note === null) return; current.billing = await api("POST", `/cred/api/admin/payments/${t.dataset.markpaid}/mark-paid`, { note }); return renderDetail(); }
      if (t.dataset.unpaid) { if (!confirm("Undo this offline payment record?")) return; current.billing = await api("POST", `/cred/api/admin/payments/${t.dataset.unpaid}/mark-paid`, { undo: true }); return renderDetail(); }
      if (t.dataset.delnote) { if (!confirm("Delete this note?")) return; await api("DELETE", `/cred/api/admin/notes/${t.dataset.delnote}`); return openDetail(id); }
      if (t.id === "refresh") return loadList();
      if (t.id === "logout") { await api("POST", "/cred/api/admin/logout"); if ((await SSO).mode === "sso") { location.href = "/auth/logout"; return; } return showLogin(); }
      switch (t.dataset.act) {
        case "verify": await api("POST", `/cred/api/admin/submissions/${id}/verify`); break;
        case "baa-cs": { if (!confirm(`Countersign this BAA as ${$("#cs-name").value} (${$("#cs-title").value})?`)) return; await api("POST", `/cred/api/admin/submissions/${id}/baa/countersign`, { name: $("#cs-name").value, title: $("#cs-title").value, date: $("#cs-date").value }); tab = "baa"; break; }
        case "genesis-retry": { if (!confirm("Send this project to Genesis again? Anything already created there is reused, not duplicated.")) return; await api("POST", `/cred/api/admin/submissions/${id}/genesis/retry`); tab = "deal"; break; }
        case "baa-reset": { if (prompt("Type RESET to void this test BAA signature (kept in history) so it can be signed again.") !== "RESET") return; await api("POST", `/cred/api/admin/submissions/${id}/baa/reset`, { confirm: "RESET" }); tab = "baa"; break; }
        case "reopen": if (!confirm("Reopen this form so the customer can edit it with the same link? Changes are recorded.")) return; await api("POST", `/cred/api/admin/submissions/${id}/reopen`); break;
        case "regen": await api("POST", `/cred/api/admin/submissions/${id}/regenerate-tasks`); break;
        case "npi": t.disabled = true; t.textContent = "Checking NPPES…"; await api("POST", `/cred/api/admin/submissions/${id}/npi-check`); tab = "checks"; break;
        case "delete": if (prompt("Type DELETE to permanently delete this test form and its files.") !== "DELETE") return; await api("DELETE", `/cred/api/admin/submissions/${id}?confirm=DELETE`); current = null; $("#detail").classList.add("hidden"); return loadList();
        case "scope": await api("PUT", `/cred/api/admin/submissions/${id}/scope`, { rec_group: $("#sc-rg").value, rec_providers: $("#sc-rp").value, providers_expected: $("#sc-pe").value, payer_target_count: $("#sc-pt").value, excluded_programs: $("#sc-ex").value, account_manager: $("#sc-am").value, narrative: $("#sc-nar").value, rcm_also_sold: $("#sc-rcm").checked }); break;
        case "note": await api("POST", `/cred/api/admin/submissions/${id}/notes`, { date: $("#n-date").value, initials: $("#n-ini").value, note: $("#n-txt").value }); break;
        case "link": { const v = $("#lk-sel").value, deal = $("#lk-deal").value.trim(); await api("POST", `/cred/api/admin/submissions/${id}/link`, { customer_id: v ? +v : null, deal_id: deal ? +deal : null }); break; }
        case "unlink": await api("POST", `/cred/api/admin/submissions/${id}/link`, { customer_id: null }); break;
        case "publish": if (!confirm("Show the proposal recap and payment schedule to the customer in their form?")) return; await api("POST", `/cred/api/admin/submissions/${id}/recap/publish`, { published: true }); tab = "billing"; break;
        case "unpublish": await api("POST", `/cred/api/admin/submissions/${id}/recap/publish`, { published: false }); tab = "billing"; break;
        case "rebuild": if (!confirm("Rebuild the unpaid installments from the Qwilr terms? Paid installments are kept.")) return; await api("POST", `/cred/api/admin/submissions/${id}/schedule/rebuild`); tab = "billing"; break;
        case "complete": { if (!confirm("Mark the initial credentialing project complete? Monthly maintenance, if any, will be marked due as invoiced separately and is not charged through Stripe.")) return; const r = await api("POST", `/cred/api/admin/submissions/${id}/project-complete`, {}); alert(r.result || "Done"); tab = "billing"; break; }
        case "uncomplete": if (!confirm("Undo project complete?")) return; await api("POST", `/cred/api/admin/submissions/${id}/project-complete`, { undo: true }); tab = "billing"; break;
        default: return;
      }
      await openDetail(id); loadList();
    } catch (e) { alert(e.message); }
  });
  api("GET", "/cred/api/admin/me").then(showDash).catch(showLogin);
})();
