/* Credentialing Kickoff wizard. The server is the source of truth for validation (errors come back on every save).
   Sensitive values (TIN, SSNs, DOBs, owner home street, bank routing/account) are sent once, stored encrypted, and only
   ever shown back as masks. They are never put in the answers object and never kept after the server accepts them. */
(() => {
  "use strict";
  const token = decodeURIComponent(location.pathname.split("/").pop());
  const $ = (s, r = document) => r.querySelector(s);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const STEPS = ["Welcome", "About you", "Business identity", "Owners & officials", "Practice & locations", "Insurance & banking",
    "Providers", "Insurance plans (payers)", "Review & submit", "Submitted"];
  const REVIEW = 8, DONE = 9;
  /* Section ids (1..7) are stable and stored as current_step; they are SHOWN easiest-first. Answers are keyed by field
     path, never by position, so reordering questions or sections never moves or loses an answer. */
  const ORDER = [1, 4, 7, 2, 3, 5, 6];
  const LAST = ORDER[ORDER.length - 1];
  const rank = (s) => (s >= 1 && s <= 7 ? ORDER.indexOf(s) + 1 : s === 0 ? 0 : s);
  const nextOf = (s) => (s === 0 ? ORDER[0] : s >= 1 && s <= 7 ? (ORDER[ORDER.indexOf(s) + 1] ?? REVIEW) : REVIEW);
  const prevOf = (s) => (s === REVIEW ? LAST : s >= 1 && s <= 7 ? (ORDER[ORDER.indexOf(s) - 1] ?? 0) : 0);
  const eb = (s) => `<p class="eyebrow">Section ${rank(s)} of ${ORDER.length}</p>`;
  let A = {}, S = {}, L = {}, step = 0, dirty = false, saveTimer = null, shownErr = new Set(), busy = false;
  const YNS = {};              // Yes clicked on a yes/no question whose details are still blank {path: "Y"}
  let SENS = {};               // pending sensitive values {path: value}; cleared once accepted
  let payerCatalog = null, payerStates = "";

  const parts = (p) => p.split(".");
  const get = (p) => parts(p).reduce((o, k) => (o == null ? undefined : o[k]), A);
  function set(p, v) {
    const ks = parts(p); let o = A;
    ks.slice(0, -1).forEach((k, i) => { if (o[k] == null || typeof o[k] !== "object") o[k] = /^\d+$/.test(ks[i + 1]) ? [] : {}; o = o[k]; });
    o[ks[ks.length - 1]] = v;
  }
  const uid = () => Array.from(crypto.getRandomValues(new Uint8Array(5)), (b) => b.toString(16).padStart(2, "0")).join("");
  const editable = () => S.status === "draft" || S.status === "editing";

  async function api(method, path, body, isForm) {
    const r = await fetch(`/cred/api/f/${encodeURIComponent(token)}${path}`, {
      method, credentials: "same-origin",
      headers: body && !isForm ? { "Content-Type": "application/json" } : {},
      body: body ? (isForm ? body : JSON.stringify(body)) : undefined,
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(d.detail || "Something went wrong."); e.status = r.status; e.data = d; throw e; }
    return d;
  }
  function setSave(cls, text) { $("#save").className = "save-state " + cls; $("#save-text").textContent = text; }
  function queueSave() { dirty = true; setSave("saving", "Saving…"); clearTimeout(saveTimer); saveTimer = setTimeout(saveNow, 700); }
  async function saveNow() {
    clearTimeout(saveTimer);
    if (!dirty || !editable()) return;
    dirty = false;
    const body = { answers: A, step };
    const sent = { ...SENS };
    if (Object.keys(sent).length) body.sensitive = sent;
    try {
      const d = await api("PUT", "/answers", body);
      const rej = new Set(d.sens_rejected || []);
      Object.keys(sent).forEach((p) => { if (!rej.has(p) && SENS[p] === sent[p]) delete SENS[p]; });
      absorb(d, false);
      if (Object.keys(sent).length) document.querySelectorAll("[data-sens]").forEach((el) => {
        if (sent[el.dataset.sens] !== undefined && !rej.has(el.dataset.sens)) { el.value = ""; updateMask(el.dataset.sens); }
      });
      setSave("saved", "Saved");
    } catch (e) {
      dirty = true;
      if (e.status === 404 || e.status === 410 || e.status === 409) return fatal(e.message);
      setSave("error", "Not saved yet, retrying…");
      saveTimer = setTimeout(saveNow, 4000);
    }
  }
  function absorb(d, replaceAnswers) {
    const keepA = A;
    S = d;
    A = replaceAnswers ? d.answers : keepA;
    paintProgress();
    refreshErrors();
  }
  /* Easy-to-read completion bar: big percentage, a friendly line and one dot per section (click to jump). */
  function paintProgress() {
    const pct = S.status && !editable() ? 100 : Math.max(0, Math.min(100, S.completeness_pct || 0));
    $("#bar").style.width = Math.max(pct, 3) + "%";
    $("#pct").textContent = pct + "%";
    const pb = $(".progress.big"); if (pb) pb.setAttribute("aria-valuenow", String(pct));
    const by = S.errors_by_step || {};
    const done = ORDER.filter((s) => !(by[s] && by[s].length)).length;
    $("#sec-done").textContent = `${done} of ${ORDER.length} sections complete`;
    $("#cheer").textContent = pct >= 100 ? "All set! 🎉" : pct >= 75 ? "Almost there!" : pct >= 50 ? "Over halfway!" : pct >= 20 ? "Great progress!" : "Great start! Easy questions first.";
    $("#dots").innerHTML = ORDER.map((s, i) => `<li><button type="button" class="dot-step ${by[s] && by[s].length ? "" : "ok"} ${s === step ? "cur" : ""}" data-goto="${s}" title="${esc(STEPS[s])}" aria-label="Section ${i + 1}: ${esc(STEPS[s])}${by[s] && by[s].length ? "" : " (complete)"}">${by[s] && by[s].length ? i + 1 : "✓"}</button><span>${esc(STEPS[s])}</span></li>`).join("");
  }
  function fatal(msg) { $("#nav").classList.add("hidden"); $("#card").innerHTML = `<div class="emoji">🔒</div><h1>${esc(msg)}</h1>`; }

  // ----------------------------------------------------------------- field builders
  const errOf = (p) => (S.errors || {})[p];
  const R = '<span class="req">*</span>';
  const fid = (p) => "f-" + p.replace(/[^a-z0-9]/gi, "-");
  function wrap(path, label, inner, hint, required = true) {
    return `<div class="field" data-field="${esc(path)}"><label for="${fid(path)}">${label}${required ? R : ""}</label>${inner}${hint ? `<div class="hint">${hint}</div>` : ""}<div class="err" data-err="${esc(path)}"></div></div>`;
  }
  function text(path, label, o = {}) {
    const v = get(path) ?? "";
    const attrs = `id="${fid(path)}" data-path="${esc(path)}" type="${o.type || "text"}" ${o.list ? `list="${o.list}"` : ""} ${o.ph ? `placeholder="${esc(o.ph)}"` : ""} ${o.ac ? `autocomplete="${o.ac}"` : 'autocomplete="off"'} ${o.inputmode ? `inputmode="${o.inputmode}"` : ""} maxlength="${o.max || 200}"`;
    const inner = o.area ? `<textarea ${attrs}>${esc(v)}</textarea>` : `<input ${attrs} value="${esc(v)}">`;
    return wrap(o.errPath || path, label, inner, o.hint, o.required !== false);
  }
  const date = (path, label, o = {}) => text(path, label, { ...o, type: "date", max: 10 });
  function chips(path, label, opts, o = {}) {
    const v = get(path) ?? "";
    const inner = `<div class="chips ${o.small ? "small" : ""}" role="radiogroup" id="${fid(path)}">` + opts.map(([val, lab]) =>
      `<button type="button" class="chip" role="radio" data-choice="${esc(path)}" data-val="${esc(val)}" aria-pressed="${v === val}">${esc(lab)}</button>`).join("") + "</div>";
    return wrap(o.errPath || path, label, inner, o.hint, o.required !== false);
  }
  const opt = (key) => (L.choices[key] || []).map((v) => [v, L.labels[v] || v]);
  const YN = [["Y", "Yes"], ["N", "No"]];
  const isNA = (v) => /^\s*(n\/?a|not applicable|does not apply|none)\s*$/i.test(v || "");
  /* Yes/No click box in front of a details field. "No" stores N/A (what the form always accepted for "none");
     "Yes" reveals the details input. Existing typed answers show as "Yes" with the text kept. */
  function yn(path, question, detailLabel, o = {}) {
    const v = get(path) ?? "";
    const state = isNA(v) ? "N" : (String(v).trim() ? "Y" : (YNS[path] || ""));
    const inner = `<div class="chips small yn" role="radiogroup" id="${fid(path)}-yn">${YN.map(([val, lab]) =>
      `<button type="button" class="chip" role="radio" data-yn="${esc(path)}" data-val="${val}" aria-pressed="${state === val}">${lab}</button>`).join("")}</div>`;
    const field = wrap(path, question, inner, state === "N" && o.noHint ? o.noHint : (state ? "" : o.hint), o.required !== false);
    return field + (state === "Y" ? text(path, detailLabel, { ...o, hint: o.detailHint, required: o.required }) : "");
  }
  function select(path, label, values, o = {}) {
    const v = get(path) || "";
    return wrap(o.errPath || path, label, `<select id="${fid(path)}" data-path="${esc(path)}"><option value="">Choose…</option>${values.map((x) => {
      const [val, lab] = Array.isArray(x) ? x : [x, x];
      return `<option value="${esc(val)}" ${val === v ? "selected" : ""}>${esc(lab)}</option>`;
    }).join("")}</select>`, o.hint, o.required !== false);
  }
  const stateSel = (path, label = "State", o = {}) => select(path, label, L.states || [], o);
  /* Sensitive field: never prefilled. Shows the mask when a value is on file; typing replaces it. */
  function secure(spath, label, errPath, o = {}) {
    const m = (S.masks || {})[spath];
    const inner = `<input id="${fid(spath)}" data-sens="${esc(spath)}" type="${o.type || "text"}" autocomplete="off" spellcheck="false" ${o.inputmode ? `inputmode="${o.inputmode}"` : ""} maxlength="${o.max || 20}" placeholder="${esc(m ? "On file: " + m + " (type to replace)" : (o.ph || ""))}">
      <div class="mask-line" data-mask="${esc(spath)}">${m ? `🔒 On file: <b>${esc(m)}</b>` : ""}</div>`;
    return wrap(errPath, label + ' <span class="lock" title="Encrypted">🔒</span>', inner, o.hint || "Stored encrypted. Only the last 4 are ever shown.", o.required !== false);
  }
  function updateMask(spath) {
    const m = (S.masks || {})[spath], el = document.querySelector(`[data-mask="${CSS.escape(spath)}"]`);
    if (el) el.innerHTML = m ? `🔒 On file: <b>${esc(m)}</b>` : "";
    const inp = document.querySelector(`[data-sens="${CSS.escape(spath)}"]`);
    if (inp && m) inp.placeholder = `On file: ${m} (type to replace)`;
  }
  function uploadBox(kind, label, hint, ref = "", required = true) {
    const u = (S.uploads || []).find((x) => x.kind === kind && (x.ref || "") === ref);
    const path = "uploads." + kind + (ref ? ":" + ref : "");
    const inner = u
      ? `<div class="upload done"><span>📎</span><span class="fname">${esc(u.name)}</span><span class="muted">${(u.size / 1024).toFixed(0)} KB</span><span class="spacer"></span><button class="btn btn-ghost btn-small" type="button" data-unupload="${u.id}">Remove</button></div>`
      : `<div class="upload"><span>⬆️</span><input type="file" id="${fid(path)}" data-upload="${kind}" data-ref="${esc(ref)}" accept="${(L.allowed_ext || []).join(",")}"><span class="muted">PDF, image, Word, Excel or CSV · up to ${L.max_upload_mb || 10} MB</span></div>`;
    return wrap(path, label, inner, hint, required);
  }
  const sec = (t) => `<h2 class="sec-title">${t}</h2>`;
  const note = (html) => `<div class="secnote">${html}</div>`;
  const zipField = (path, label = "ZIP") => text(path, label, { inputmode: "numeric", max: 10, hint: "City and state fill in from the ZIP." });
  const verifyBtn = (prefix) => `<div class="btn-row tight"><button class="btn btn-ghost btn-small" type="button" data-verify="${esc(prefix)}">✓ Check address${S.lookups && S.lookups.usps ? " with USPS" : ""}</button></div><div class="verify-out" id="verify-${fid(prefix)}"></div>`;
  function addressBlock(prefix, title) {
    return `<div class="addr"><h3>${title}</h3>
      <div class="row-3">${zipField(prefix + ".zip")}${text(prefix + ".city", "City")}${stateSel(prefix + ".state")}</div>
      ${text(prefix + ".street1", "Street address", { ac: "address-line1" })}
      ${text(prefix + ".street2", "Suite / unit", { required: false, ac: "address-line2" })}${verifyBtn(prefix)}</div>`;
  }
  const tmplLinks = () => (L.templates || []).filter((t) => t.file.startsWith("bank")).map((t) => `<a href="/cred/static/templates/${esc(t.file)}" download>${esc(t.label)}</a>`).join(" · ");

  // ----------------------------------------------------------------- "please confirm" questions (Pending CW onboarding)
  const CLAR = {};             // typed answers not yet saved {id: text}
  let clarTimer = null;
  function clarPanel() {
    const qs = S.clarifications || [];
    if (!qs.length) return "";
    const left = qs.filter((q) => q.status !== "answered").length;
    return `<div class="callout clar" id="clar"><b>A few details to confirm</b>${left ? ` <span class="pill bad">${left} open</span>` : ' <span class="pill ok">All answered</span>'}
      <p class="hint">We matched what you shared with us during the sale to public records (like the NPI Registry). A quick answer to each question below helps us get your enrollments right the first time. Your answers save automatically.</p>
      ${qs.map((q) => `<div class="field"><label for="clar-${q.id}">${esc(q.question)}</label>${q.context ? `<div class="hint">${esc(q.context)}</div>` : ""}
        <textarea id="clar-${q.id}" data-clar="${q.id}" maxlength="1000" placeholder="Your answer">${esc(CLAR[q.id] ?? q.answer ?? "")}</textarea></div>`).join("")}
      <div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="saveclar">Save my answers</button></div></div>`;
  }
  async function saveClar(showToast) {
    clearTimeout(clarTimer);
    const ids = Object.keys(CLAR);
    if (!ids.length) { if (showToast) toast("Saved"); return; }
    const body = { answers: {} };
    ids.forEach((k) => { body.answers[k] = CLAR[k]; });
    try {
      const d = await api("PUT", "/clarifications", body);
      ids.forEach((k) => { if (CLAR[k] === body.answers[k]) delete CLAR[k]; });
      S.clarifications = d.clarifications;
      if (showToast) { toast("Thanks! Your answers are saved."); render(true); }
    } catch (e) { toast(e.message); }
  }


  // ----------------------------------------------------------------- "here's what we heard" recap (signed Qwilr proposal)
  const money = (v) => v == null ? "" : "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: Number(v) % 1 ? 2 : 0, maximumFractionDigits: 2 });
  const longDate = (iso) => { if (!iso) return ""; const [y, m, d] = iso.slice(0, 10).split("-").map(Number); return new Date(y, m - 1, d).toLocaleDateString("en-US", { month: "long", day: "numeric", year: "numeric" }); };
  let recapNote = null, recapTimer = null;
  function recapPanel() {
    const r = S.recap; if (!r) return "";
    const facts = [["🚀", "Project start", r.start_date ? longDate(r.start_date) : "As soon as this form is in"],
      ["👩‍⚕️", "Providers to credential", r.provider_count || "—"], ...(r.payer_count ? [["🏥", "Insurance plans per provider", r.payer_count]] : []),
      ...(r.location ? [["📍", "Location", r.location]] : [])];
    const items = (r.line_items || []).map((x) => `<tr><td>${esc(x.name)}${x.qty && x.qty !== 1 ? ` <span class="muted">× ${x.qty}</span>` : ""}</td><td class="num">${money(x.line_total)}${x.billing === "monthly" ? "/mo" : ""}</td></tr>`).join("");
    const conf = r.confirmed || "";
    const p = S.payments;
    return `<div class="recap" id="recap"><p class="eyebrow">Here's what we heard from you</p>
      ${r.summary ? `<p class="recap-sum">${esc(r.summary)}</p>` : ""}
      <div class="facts">${facts.map(([i, k, v]) => `<div class="fact"><span class="fi">${i}</span><div><small>${esc(k)}</small><b>${esc(v)}</b></div></div>`).join("")}</div>
      ${r.goals && r.goals.length ? `<h3>Your goals</h3><ul class="ticks">${r.goals.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>` : ""}
      ${r.special_notes && r.special_notes.length ? `<h3>Things we'll keep in mind</h3><ul class="notes">${r.special_notes.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>` : ""}
      ${items ? `<details class="sold"><summary>What's included in your agreement</summary><table class="sold-t"><tbody>${items}</tbody></table></details>` : ""}
      <div class="field yn-recap"><label>Did we get this right?</label><div class="chips small" role="radiogroup">${YN.map(([v, lab]) => `<button type="button" class="chip" role="radio" data-recap="${v}" aria-pressed="${conf === v}">${v === "Y" ? "Yes, that's right" : "Not quite"}</button>`).join("")}</div>
        ${conf === "Y" ? '<div class="hint ok-hint">Thank you! Let\'s get started.</div>' : ""}
        ${conf === "N" ? `<textarea id="recap-note" data-recapnote="1" maxlength="2000" placeholder="What should we correct? (it saves automatically)">${esc(recapNote ?? r.correction ?? "")}</textarea>` : ""}</div>
      ${p && p.items.length ? `<div class="pay-teaser">💳 ${p.due_now_cents ? `Your first invoice (<b>${esc(p.items.find((x) => x.status === "due" && x.kind === "one_time")?.amount || "")}</b>) is ready.` : "Your payment schedule is ready."} <button class="btn-link" type="button" id="gopay">See invoice &amp; payment options</button></div>` : ""}
    </div>`;
  }
  async function saveRecap(confirmed, correction) {
    try { const d = await api("PUT", "/recap-confirm", { confirmed, correction }); S.recap = d.recap; } catch (e) { toast(e.message); }
  }

  // ----------------------------------------------------------------- invoice & payment section (end of the process)
  const PAYLAB = { due: ["bad", "Due now"], scheduled: ["warn", "Scheduled"], paid: ["ok", "Paid"], waiting: ["", "After project completion"], active: ["ok", "Active"], cancelled: ["", "Cancelled"] };
  function paySection() {
    const p = S.payments; if (!p || !p.items.length) return "";
    const rows = p.items.map((x) => {
      const [cls, lab] = PAYLAB[x.status] || ["", x.status];
      const canPay = p.stripe_enabled && ((x.kind === "one_time" && ["due", "scheduled"].includes(x.status)) || (x.kind === "maintenance" && x.status === "due"));
      const when = x.status === "paid" ? `Paid ${fmtDate((x.paid_at || "").slice(0, 10))}` : x.kind === "maintenance" ? esc(x.due_label) : x.status === "due" ? "Due now" : `${esc(x.due_label)} · ${fmtDate(x.due_date)}`;
      return `<tr><td><b>${esc(x.label)}</b><div class="hint">${when}</div></td><td class="num">${esc(x.amount)}${x.kind === "maintenance" ? "/month" : ""}</td>
        <td><span class="pill ${cls}">${lab}</span></td><td>${canPay ? `<button class="btn ${x.status === "due" ? "btn-primary" : "btn-ghost"} btn-small" type="button" data-pay="${x.id}">${x.kind === "maintenance" ? "Start monthly plan" : x.status === "due" ? "Pay now" : "Pay early"}</button>` : ""}</td></tr>`;
    }).join("");
    const maint = p.items.find((x) => x.kind === "maintenance");
    const terms = (S.recap && S.recap.terms) || [];
    return `<div class="paybox" id="pay"><p class="eyebrow">Invoice &amp; payment</p><h2>Your payment schedule</h2>
      <p class="lead">Based on the agreement you signed. ${p.due_now_cents ? "The first payment is due now." : ""}</p>
      <div class="tablewrap"><table class="pay-t"><tbody>${rows}</tbody></table></div>
      ${maint && maint.status === "waiting" ? `<p class="hint">Monthly maintenance (${esc(maint.amount)}/month) does not start until your initial credentialing project is complete. We'll let you know before the first monthly charge.</p>` : ""}
      ${p.stripe_enabled ? `<p class="hint">🔒 Payments are processed securely by Stripe in a new tab. We never see or store your card number.</p>`
        : `<div class="callout"><b>Online payment setup is coming soon.</b> Your CHS team will send you payment instructions. Nothing is due through this page yet.</div>`}
      ${terms.length ? `<details class="terms"><summary>Payment terms</summary><ul>${terms.map((t) => `<li>${esc(t)}</li>`).join("")}</ul></details>` : ""}
    </div>`;
  }
  async function startPay(btn) {
    btn.disabled = true;
    const w = window.open("", "_blank");
    try {
      const d = await api("POST", `/payments/${encodeURIComponent(btn.dataset.pay)}/checkout`, {});
      if (w) w.location.href = d.url; else location.href = d.url;
      toast("The secure payment page opened in a new tab.");
    } catch (e) { if (w) w.close(); toast(e.message); } finally { btn.disabled = false; }
  }

  // ----------------------------------------------------------------- lookups (ZIP, address check, NPI search)
  const zipTimers = {};
  function zipAutofill(path, value) {
    const z = (value || "").replace(/\D/g, "").slice(0, 5);
    if (z.length !== 5) return;
    const base = path.replace(/\.(home_)?zip$/, ""), home = /\.home_zip$/.test(path);
    clearTimeout(zipTimers[path]);
    zipTimers[path] = setTimeout(async () => {
      try {
        const d = await api("GET", `/zip/${z}`);
        if (d.result !== "found") return;
        const cityP = home ? `${base}.home_city` : `${base}.city`, stP = home ? `${base}.home_state` : `${base}.state`;
        let changed = false;
        if (!get(cityP)) { set(cityP, d.city); changed = true; }
        if (!get(stP)) { set(stP, d.state); changed = true; }
        if (/^locations\.\d+$/.test(base) && !get(`${base}.county`) && d.county) { set(`${base}.county`, d.county); changed = true; }
        if (changed) { dirty = true; await saveNow(); render(true); toast(`📍 ${d.city}, ${d.state}${d.county ? " · " + d.county + " County" : ""} (from the ZIP)`); }
      } catch { /* lookup is a convenience only */ }
    }, 350);
  }
  async function verifyAddress(btn) {
    const pre = btn.dataset.verify, out = document.getElementById("verify-" + fid(pre));
    const q = { street1: get(pre + ".street1") || "", street2: get(pre + ".street2") || "", city: get(pre + ".city") || "", state: get(pre + ".state") || "", zip: get(pre + ".zip") || "" };
    if ((q.street1 || "").length < 4) return toast("Enter the street address first.");
    btn.disabled = true; if (out) out.textContent = "Checking…";
    try {
      const d = await api("POST", "/address-verify", q);
      if (d.result !== "found") { if (out) out.innerHTML = d.result === "not_found" ? "We couldn't match that address. Please double-check it (no PO boxes for practice locations)." : "Address check is unavailable right now; you can continue."; return; }
      verifyAddress.last = { pre, d };
      const line = `${d.street1}${d.street2 ? ", " + d.street2 : ""}, ${d.city}, ${d.state} ${d.zip}${d.county ? " · " + d.county + " County" : ""}`;
      if (out) out.innerHTML = `<div class="suggest-box">✓ ${esc(d.source)} match: <b>${esc(line)}</b> <button class="btn btn-ghost btn-small" type="button" data-useaddr="1">Use this</button></div>`;
    } catch (e) { if (out) out.textContent = e.message; } finally { btn.disabled = false; }
  }
  async function useAddress() {
    const v = verifyAddress.last; if (!v) return;
    const { pre, d } = v;
    ["street1", "street2", "city", "state", "zip"].forEach((k) => { if (d[k]) set(`${pre}.${k}`, d[k]); });
    if (/^locations\.\d+$/.test(pre) && d.county) set(`${pre}.county`, d.county);
    dirty = true; await saveNow(); render(true); toast("Address updated.");
  }
  async function npiFind(btn) {
    const which = btn.dataset.npifind, box = document.getElementById("npifind-" + which);
    if (!box) return;
    const st = (get("locations.0.state") || get("practice.mailing.state") || "");
    if (which === "group") {
      box.innerHTML = `<div class="findrow"><input type="search" id="nf-org" placeholder="Practice / organization name" value="${esc(get("business.legal_name") || S.invited_practice || "")}"><input type="text" id="nf-st" maxlength="2" placeholder="State" value="${esc(st)}"><button class="btn btn-ghost btn-small" type="button" data-npigo="group">Search</button></div><div id="nf-res-group"></div>`;
    } else {
      const r = get(`providers.list.${which}`) || {};
      box.innerHTML = `<div class="findrow"><input type="text" id="nf-first-${which}" placeholder="First name" value="${esc(r.first || "")}"><input type="text" id="nf-last-${which}" placeholder="Last name" value="${esc(r.last || "")}"><input type="text" id="nf-st-${which}" maxlength="2" placeholder="State" value="${esc(st)}"><button class="btn btn-ghost btn-small" type="button" data-npigo="${which}">Search</button></div><div id="nf-res-${which}"></div>`;
    }
  }
  async function npiGo(btn) {
    const which = btn.dataset.npigo, res = document.getElementById("nf-res-" + which);
    const q = which === "group" ? `org=${encodeURIComponent($("#nf-org").value)}&state=${encodeURIComponent($("#nf-st").value)}`
      : `first=${encodeURIComponent($(`#nf-first-${which}`).value)}&last=${encodeURIComponent($(`#nf-last-${which}`).value)}&state=${encodeURIComponent($(`#nf-st-${which}`).value)}`;
    btn.disabled = true; res.textContent = "Searching the NPI Registry…";
    try {
      const d = await api("GET", `/npi-search?${q}`);
      res.innerHTML = d.results.length ? `<ul class="npi-pick">${d.results.map((x) => `<li><button class="btn-link" type="button" data-npipick="${esc(which)}" data-npival="${esc(x.npi)}">${esc(x.name)}${x.credential ? ", " + esc(x.credential) : ""}</button> <span class="muted">NPI ${esc(x.npi)} · ${esc(x.taxonomy)} · ${esc(x.city)}, ${esc(x.state)}</span></li>`).join("")}</ul>`
        : (d.result === "invalid" ? "Enter a last name (or the practice name) first." : "No match. Try fewer letters or another state.");
    } catch (e) { res.textContent = e.message; } finally { btn.disabled = false; }
  }
  async function npiPick(btn) {
    const which = btn.dataset.npipick, path = which === "group" ? "business.type2_npi" : `providers.list.${which}.npi`;
    set(path, btn.dataset.npival); dirty = true; await saveNow(); render(true);
    const b = document.querySelector(`[data-npi="${CSS.escape(path)}"]`); if (b) npiLookup(b);
  }

  // ----------------------------------------------------------------- steps
  const editBanner = () => S.status === "editing" ? `<div class="callout editing">✏️ You're updating a form you already submitted. Every change is recorded for your PPS team. Click <b>Resubmit</b> on the last page when you're done.</div>` : "";
  const views = {
    0() {
      const who = S.invited_contact_name ? `, ${esc(S.invited_contact_name.split(" ")[0])}` : "";
      return `${editBanner()}<div class="emoji">👋</div><p class="eyebrow">Credentialing Kickoff</p><h1>Welcome${who}!</h1>
        <p class="lead">This form collects everything Physician Practice Specialists (PPS) needs to enroll your group and providers with Medicare, Medicaid and commercial insurance plans.</p>
        ${recapPanel()}
        ${clarPanel()}
        <p>We start with the quick, click-to-answer questions and save the paperwork for last. Most questions are a simple <b>Yes</b> or <b>No</b>. You don't have to finish in one sitting: answers save automatically, and you can come back with your private link. Nothing is sent to PPS until you click <b>Submit</b>, and you can still edit after submitting.</p>
        <div class="resume"><b>Your private link</b> (bookmark or copy it to finish later):<br><code id="rl">${esc(S.resume_link)}</code><div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="copy">Copy link</button></div></div>
        <div class="callout privacy"><b>Have these handy:</b> IRS EIN letter (CP575 or 147C), signed W-9, lease for each location, liability insurance certificates, a bank letter or voided check, and for each provider: license, DEA, malpractice certificate, CV, NPI and CAQH ID.</div>
        <div class="callout"><b>We never ask for passwords.</b> Not for CAQH, PECOS, payer websites or your bank. When we need access, we'll ask you to grant it to PPS directly.</div>
        <span class="hipaa">🛡️ SSNs, birth dates, TIN and bank numbers are encrypted · private uploads</span>`;
    },
    1() {
      return `${editBanner()}${eb(1)}<h1>About you</h1>
        ${note("Quick ones first: just click your answers.")}
        ${sec("Your situation")}
        ${chips("situation.medicare", "Do you want to enroll with Medicare?", YN, { small: true })}
        ${chips("situation.medicaid", "Do you want to enroll with Medicaid?", YN, { small: true })}
        ${chips("situation.california", "Is any practice location in California?", YN, { small: true, hint: "California Medi-Cal has extra steps; we'll plan for them." })}
        ${chips("situation.ein_registered", "Is the business already registered with the IRS (do you have an EIN / TIN)?", YN, { small: true })}
        ${chips("situation.kind", "Which best describes your practice?", opt("situation.kind"))}
        ${get("situation.kind") === "other" ? text("situation.other", "Tell us a bit more", { area: true, max: 1000 }) : ""}
        ${chips("business.npi_status", "Does your group already have its own (Type 2) NPI?", [["have", "Yes"], ["need", "No, we need one"]], { small: true })}
        ${get("business.npi_status") === "have" ? `<div class="row-npi">${text("business.type2_npi", "Group NPI (Type 2)", { inputmode: "numeric", max: 10, hint: "We'll fill in your practice name, address and phone from the national NPI Registry." })}<button class="btn btn-ghost btn-small" type="button" data-npi="business.type2_npi">Look up &amp; fill</button></div><div class="npi-out" id="npi-${fid("business.type2_npi")}"></div>
          <button class="btn-link" type="button" data-npifind="group">Don't know it? Search the NPI Registry</button><div id="npifind-group"></div>` : ""}
        ${sec("Who should we contact?")}
        ${text("contact.name", "Your name", { ac: "name" })}
        <div class="row-2">${text("contact.email", "Email", { type: "email", ac: "email" })}${text("contact.phone", "Phone", { type: "tel", ac: "tel", ph: "(555) 123-4567" })}</div>`;
    },
    2() {
      const ein = get("situation.ein_registered") === "Y";
      return `${editBanner()}${eb(2)}<h1>Business identity</h1>
        ${chips("business.dba_yn", "Do you operate under a DBA (doing business as) name?", YN, { small: true })}
        ${chips("business.license", "Does your city/county/state require a business license?", opt("business.license"), { small: true })}
        ${chips("business.entity_type", "Entity type", opt("business.entity_type"), { small: true })}
        ${note("Payers reject applications when names don't match. Enter the legal name <b>exactly</b> as it appears on your IRS letter (CP575 / 147C).")}
        ${text("business.legal_name", "Legal business name")}
        ${ein ? `${secure("business.tin", "TIN / EIN", "business.tin", { inputmode: "numeric", ph: "12-3456789", max: 12 })}
          ${uploadBox("ein_letter", "IRS EIN letter (CP575 or 147C)", `The CP575 is the letter the IRS mailed when your EIN was assigned. Lost it? Call the IRS Business & Specialty Tax Line for a 147C copy (<a href="${esc(L.irs.cp575)}" target="_blank" rel="noopener">irs.gov</a>).`)}`
          : note(`No EIN yet? We'll add a task for you to <a href="${esc(L.irs.ein_apply)}" target="_blank" rel="noopener">apply online at irs.gov</a> and upload the CP575 letter when it arrives.`)}
        ${get("business.dba_yn") === "Y" ? text("business.dba_name", "DBA name") + uploadBox("dba_proof", "Proof of DBA", "Assumed-name certificate or state filing.") : ""}
        ${get("business.license") === "Y" ? `<div class="row-3">${text("business.license_number", "License number")}${stateSel("business.license_state", "State", { required: false })}${date("business.license_exp", "Expires", { required: false })}</div>${uploadBox("business_license", "Business license copy")}` : ""}
        <div class="row-2">${text("business.specialty", "Practice specialty", { list: "dl-spec" })}${date("business.opening_date", "Practice opening date", { hint: "The date you opened or plan to open. Enrollments typically take 45 to 65+ business days." })}</div>
        ${yn("business.ehr", "Do you use an EHR / practice management system yet?", "Which EHR / practice management system?", { list: "dl-ehr" })}
        ${yn("business.billing_agency", "Does someone already do your billing (in-house or a billing company)?", "Who does your billing?")}
        ${uploadBox("w9", "Signed and dated W-9", `Use the current IRS form (<a href="${esc(L.irs.w9)}" target="_blank" rel="noopener">download the W-9 from irs.gov</a>). The name and TIN must match your IRS letter, and the address should be your remittance address.`)}
        <datalist id="dl-spec">${(L.specialties || []).map((s) => `<option value="${esc(s)}">`).join("")}</datalist>
        <datalist id="dl-ehr">${(L.ehrs || []).map((s) => `<option value="${esc(s)}">`).join("")}</datalist>`;
    },
    3() {
      const n = +get("owners.count") || 0;
      const list = get("owners.list") || [];
      while (list.length < n) list.push({ uid: uid() });
      set("owners.list", list);
      const cards = list.slice(0, n).map((o, i) => {
        const p = `owners.list.${i}`;
        return `<div class="addr"><h3>Owner ${i + 1}</h3>
          <div class="row-3">${text(p + ".name", "Full legal name")}${text(p + ".title", "Title", { required: false })}${text(p + ".pct", "% owned", { inputmode: "decimal", max: 6 })}</div>
          <div class="row-2">${secure(`owners.${o.uid}.dob`, "Date of birth", p + ".dob", { type: "date", max: 10, hint: "Encrypted. Only the birth year is shown back." })}${secure(`owners.${o.uid}.ssn`, "SSN", p + ".ssn", { inputmode: "numeric", ph: "123-45-6789", max: 11 })}</div>
          <div class="row-3">${text(p + ".birth_city", "City of birth")}${text(p + ".birth_state", "State of birth", { required: false, hint: "If born in the US." })}${text(p + ".birth_country", "Country of birth")}</div>
          ${secure(`owners.${o.uid}.home_street`, "Home street address", p + ".home_street", { max: 200, ph: "123 Main St" })}
          <div class="row-3">${zipField(p + ".home_zip")}${text(p + ".home_city", "City")}${stateSel(p + ".home_state")}</div></div>`;
      }).join("");
      const signerOpts = list.slice(0, n).map((o, i) => [String(i), o.name || `Owner ${i + 1}`]).concat([["other", "Someone else"]]);
      return `${editBanner()}${eb(3)}<h1>Owners & officials</h1>
        ${note("Medicare and Medicaid require every owner with 5% or more, and managing officials. Ownership should total 100%.")}
        ${chips("owners.count", "How many owners (5% or more)?", opt("owners.count"), { small: true })}
        ${cards}<div class="err" data-err="owners.total_pct"></div>
        ${n ? chips("signer.mode", "Who can sign contracts and add providers to your group (authorized official)?", signerOpts) : ""}
        ${get("signer.mode") === "other" ? `<div class="row-2">${text("signer.name", "Name")}${text("signer.title", "Title")}</div><div class="row-2">${text("signer.email", "Email", { type: "email" })}${text("signer.phone", "Phone", { type: "tel" })}</div>` : ""}
        ${sec("Office manager")}
        ${yn("office_manager.name", "Do you have an office manager?", "Office manager name")}
        ${isNA(get("office_manager.name")) || !get("office_manager.name") ? "" : `<div class="row-2">${text("office_manager.email", "Email", { type: "email" })}${text("office_manager.phone", "Phone", { type: "tel" })}</div>`}`;
    },
    4() {
      const cnt = get("practice.location_count") || "";
      const n = { "1": 1, "2": 2, "3": 3, "4": 4, "5+": 4 }[cnt] || 0;
      const locs = get("locations") || [];
      while (locs.length < n) locs.push({});
      set("locations", locs);
      const days = [["mon", "Monday"], ["tue", "Tuesday"], ["wed", "Wednesday"], ["thu", "Thursday"], ["fri", "Friday"], ["sat", "Saturday"], ["sun", "Sunday"]];
      const hrs = days.map(([d, name]) => {
        const h = get(`practice.hours.${d}`) || {};
        return `<div class="hrow" data-field="practice.hours.${d}"><span>${name}</span>
          <input type="time" aria-label="${name} opens" data-path="practice.hours.${d}.open" value="${esc(h.open || "")}" ${h.closed ? "disabled" : ""}>
          <input type="time" aria-label="${name} closes" data-path="practice.hours.${d}.close" value="${esc(h.close || "")}" ${h.closed ? "disabled" : ""}>
          <label class="inline"><input type="checkbox" data-closed="${d}" ${h.closed ? "checked" : ""}> Closed</label>
          <div class="err" data-err="practice.hours.${d}"></div></div>`;
      }).join("");
      const cards = locs.slice(0, n).map((l, i) => {
        const p = `locations.${i}`;
        return `<div class="addr"><h3>${i ? `Location ${i + 1}` : "Primary practice location"}</h3>
          <div class="row-3">${zipField(p + ".zip")}${text(p + ".city", "City")}${stateSel(p + ".state")}</div>
          ${text(p + ".street1", "Street address (no PO boxes)")}${text(p + ".street2", "Suite / unit", { required: false })}
          <div class="row-2">${text(p + ".county", "County", { hint: "Filled from the ZIP or the address check." })}${i ? text(p + ".phone", "Location phone", { type: "tel" }) : ""}</div>
          ${verifyBtn(p)}
          ${text(p + ".name", "Location name", { required: false })}
          <h4>Proof of location</h4>
          <div class="row-3">${text(p + ".landlord", "Landlord / property owner", { required: false })}${date(p + ".lease_start", "Lease start")}${date(p + ".lease_end", "Lease end", { required: false })}</div>
          ${uploadBox("lease", "Lease or other proof of location", "A signed lease, or a utility bill / occupancy letter if you own the space.", String(i))}</div>`;
      }).join("");
      return `${editBanner()}${eb(4)}<h1>Practice & locations</h1>
        ${chips("practice.location_count", "How many practice locations?", opt("practice.location_count"), { small: true })}
        ${chips("practice.mailing_same", "Is your mailing address the same as the primary location?", YN, { small: true })}
        ${chips("practice.remit_mode", "Where should payers send payments and correspondence (remittance address)?", opt("practice.remit_mode"))}
        ${yn("practice.fax", "Do you have a practice fax number?", "Practice fax", { type: "tel" })}
        ${yn("practice.website", "Does the practice have a website?", "Website", { hint: "Payers list it in their directories." })}
        ${yn("practice.patient_limits", "Do you limit which patients you see (for example ages 18+, or new patients by referral only)?", "Describe the patient limitations")}
        ${sec("Contact details")}
        <div class="row-2">${text("practice.phone", "Practice phone", { type: "tel" })}${text("practice.email", "Practice email", { type: "email" })}</div>
        ${sec("Locations")}
        ${cards}
        ${cnt === "5+" ? uploadBox("address_file", "List of all locations", "Address, county and phone for each. The first four can be entered above.") : ""}
        ${sec("Office hours")}<div class="hours" data-field="practice.hours">${hrs}<div class="err" data-err="practice.hours"></div></div>
        ${n > 1 ? chips("practice.hours_same_all", "Same hours at every location?", YN, { small: true }) : ""}
        ${n > 1 && get("practice.hours_same_all") === "N" ? text("practice.hours_notes", "Hours at the other locations", { area: true, max: 1000 }) : ""}
        ${get("practice.mailing_same") === "N" || get("practice.remit_mode") === "other" ? sec("Mailing & payment addresses") : ""}
        ${get("practice.mailing_same") === "N" ? addressBlock("practice.mailing", "Mailing address") : ""}
        ${get("practice.remit_mode") === "other" ? addressBlock("practice.remit", "Remittance address") : ""}`;
    },
    5() {
      const cov = (k, name) => `${chips(`coverage.${k}`, `Do you have ${name} insurance?`, opt(`coverage.${k}`), { small: true })}
        ${get(`coverage.${k}`) === "Y" ? `<div class="row-2">${text(`coverage.${k}_carrier`, "Carrier")}${text(`coverage.${k}_policy`, "Policy number")}</div>
          <div class="row-2">${date(`coverage.${k}_eff`, "Effective date", { required: false })}${date(`coverage.${k}_exp`, "Expiration date")}</div>
          ${uploadBox(`${k}_coi`, `${name[0].toUpperCase() + name.slice(1)} certificate of insurance (COI)`, "A quote with a future effective date is OK for a new practice.")}` : ""}`;
      return `${editBanner()}${eb(5)}<h1>Insurance & banking</h1>
        ${sec("Lab (CLIA)")}
        ${chips("coverage.clia", "Do you perform lab tests on site (CLIA certificate)?", opt("coverage.clia"), { small: true })}
        ${get("coverage.clia") === "Y" ? text("coverage.clia_number", "CLIA number", { ph: "12D3456789", max: 12 }) + uploadBox("clia_cert", "CLIA certificate") : ""}
        ${sec("Business insurance")}${cov("gl", "general liability")}${cov("wc", "workers' compensation")}
        ${sec("Direct deposit (EFT)")}
        ${note(`Payers deposit payments into this account. The name on the account must <b>exactly</b> match your legal business name. Need a letter? Templates: ${tmplLinks()}`)}
        ${chips("banking.doc_type", "Which document will you upload?", opt("banking.doc_type"), { small: true })}
        ${uploadBox("eft_doc", "Bank letter or voided check", "Must show the bank name, the account holder name, and the routing and account numbers.")}
        <div class="row-2">${text("banking.bank_name", "Bank name")}${chips("banking.account_type", "Account type", opt("banking.account_type"), { small: true })}</div>
        ${text("banking.account_name", "Name on the account", { hint: `Must match: <b>${esc(get("business.legal_name") || "your legal business name")}</b>` })}
        <div class="row-2">${secure("banking.routing", "Routing (ABA) number", "banking.routing", { inputmode: "numeric", max: 9, ph: "9 digits" })}${secure("banking.account", "Account number", "banking.account", { inputmode: "numeric", max: 17 })}</div>`;
    },
    6() {
      const rows = get("providers.list") || [];
      const max = L.max_providers || 15;
      const creds = (L.credentials || []).map((c) => [c, c]);
      const cards = rows.map((r, i) => {
        const p = `providers.list.${i}`;
        if (!r.uid) r.uid = uid();
        const lic = (r.licenses && r.licenses.length ? r.licenses : (r.licenses = [{}])).map((x, j) => `<div class="row-lic">
            ${stateSel(`${p}.licenses.${j}.state`, "License state")}${text(`${p}.licenses.${j}.number`, "License number")}${text(`${p}.licenses.${j}.type`, "Type", { required: false })}${date(`${p}.licenses.${j}.exp`, "Expires")}
            ${j ? `<button class="btn-link" type="button" data-dellic="${i}:${j}">Remove</button>` : ""}</div>`).join("");
        return `<div class="addr prov"><div class="prov-head"><h3>Provider ${i + 1}${r.first || r.last ? ": " + esc(`${r.first || ""} ${r.last || ""}`) : ""}</h3><button class="btn-link" type="button" data-delprov="${i}">Remove provider</button></div>
          <div class="row-npi">${text(p + ".npi", "Individual NPI (Type 1)", { inputmode: "numeric", max: 10, hint: "Click Look up &amp; fill: name, credentials, specialty, taxonomy and license come from the NPI Registry." })}<button class="btn btn-ghost btn-small" type="button" data-npi="${p}.npi" data-prov="${i}">Look up &amp; fill</button></div><div class="npi-out" id="npi-${fid(p + ".npi")}"></div>
          ${r.npi ? "" : `<button class="btn-link" type="button" data-npifind="${i}">Don't know the NPI? Search by name</button><div id="npifind-${i}"></div>`}
          <div class="row-3">${text(p + ".first", "First name")}${text(p + ".last", "Last name")}${select(p + ".credentials", "Degree / credentials", creds)}</div>
          <div class="row-2">${text(p + ".specialty", "Specialty", { list: "dl-spec" })}${text(p + ".taxonomy", "Taxonomy code", { required: false, hint: "Filled from NPPES when you look up the NPI." })}</div>
          <div class="row-3">${text(p + ".email", "Email", { type: "email" })}${text(p + ".phone", "Phone", { type: "tel", required: false })}${date(p + ".start_date", "Start date with your group")}</div>
          <div class="row-2">${secure(`providers.${r.uid}.dob`, "Date of birth", p + ".dob", { type: "date", max: 10, hint: "Encrypted. Only the birth year is shown back." })}${secure(`providers.${r.uid}.ssn`, "SSN", p + ".ssn", { inputmode: "numeric", ph: "123-45-6789", max: 11 })}</div>
          <h4>State licenses</h4>${lic}<div class="err" data-err="${p}.licenses"></div><button class="btn btn-ghost btn-small" type="button" data-addlic="${i}">+ Add another state license</button>
          <h4>DEA & board certification</h4>
          ${chips(p + ".dea_yn", "DEA registration?", opt("provider.dea_yn"), { small: true })}
          ${r.dea_yn === "Y" ? `<div class="row-3">${text(p + ".dea_number", "DEA number", { max: 9 })}${stateSel(p + ".dea_state", "DEA state", { required: false })}${date(p + ".dea_exp", "Expires")}</div>` : ""}
          ${chips(p + ".board", "Board certified?", opt("provider.board"), { small: true })}
          ${r.board === "Y" ? `<div class="row-2">${text(p + ".board_name", "Certifying board")}${date(p + ".board_exp", "Expires", { required: false })}</div>` : ""}
          <h4>CAQH ProView</h4>
          ${chips(p + ".caqh_status", "CAQH ProView profile", opt("provider.caqh_status"))}
          ${["active", "needs_update"].includes(r.caqh_status) ? `${text(p + ".caqh_id", "CAQH ID", { inputmode: "numeric", max: 9 })}
            ${chips(p + ".caqh_access", "Has PPS been granted access to this CAQH profile?", YN, { small: true })}
            ${r.caqh_access === "N" ? text(p + ".caqh_login_holder", "Who holds the CAQH login?", { hint: "Just the person's name or role. Please don't send the password; we'll ask them to grant PPS access." }) : ""}` : ""}
          <h4>Medicare</h4>
          ${chips(p + ".pecos_access", "Can PPS access this provider in PECOS (I&A surrogacy)?", opt("provider.pecos_access"), { small: true })}
          ${yn(p + ".medicare_ptan", "Does this provider already have a Medicare PTAN?", "Existing Medicare PTAN", { required: false })}
          <h4>Malpractice insurance</h4>
          ${yn(p + ".mal_carrier", "Does this provider have their own malpractice policy?", "Malpractice carrier", { noHint: "OK: we'll note they're covered under the group policy." })}
          ${!isNA(r.mal_carrier) && r.mal_carrier ? `<div class="row-2">${text(p + ".mal_policy", "Policy number", { required: false })}${text(p + ".mal_limits", "Limits", { required: false, ph: "1M/3M" })}</div>
          ${date(p + ".mal_exp", "Expires", { required: false })}` : ""}
          ${uploadBox("provider_coi", "Malpractice certificate of insurance", "", r.uid)}
          <h4>Education & history</h4>
          ${uploadBox("provider_cv", "CV (5-year work history, month/year)", "", r.uid)}
          ${text(p + ".education", "Professional school, degree and graduation year", { area: true, max: 2000 })}
          ${yn(p + ".training", "Did this provider complete a residency, fellowship or supervised training?", "Residency / fellowship / supervised training", { area: true, required: false, max: 2000 })}
          ${yn(p + ".hospitals", "Does this provider have hospital privileges?", "Hospital privileges", { area: true, required: false, max: 2000 })}
          ${yn(p + ".gaps", "Any gap over 6 months in work history in the last 5 years?", "Please explain the gap(s)", { area: true, max: 2000 })}
          ${yn(p + ".existing_enrollments", "Is this provider already enrolled with any insurance plans?", "Which plans?", { area: true, required: false, max: 2000 })}</div>`;
      }).join("");
      return `${editBanner()}${eb(6)}<h1>Providers</h1>
        ${note("Add each provider who will be credentialed. Tip: enter the NPI and click <b>Look up &amp; fill</b> to fill name, credentials and taxonomy from the national registry.")}
        <div class="err" data-err="providers.list"></div>${cards}
        ${rows.length < max ? `<button class="btn btn-ghost" type="button" id="addprov">+ Add a provider</button>` : `<p class="muted">Up to ${max} providers here; upload a roster for the rest.</p>`}
        <div class="mt"><div class="field"><label>Do you have more than ${max} providers?</label><div class="chips small" role="radiogroup">${YN.map(([v, lab]) => `<button type="button" class="chip" role="radio" data-roster="${v}" aria-pressed="${(get("providers.roster") ? "Y" : "N") === v}">${lab}</button>`).join("")}</div><div class="hint">Yes lets you upload a roster spreadsheet instead of typing everyone in.</div></div></div>
        ${get("providers.roster") ? uploadBox("provider_roster", "Provider roster", `Use our <a href="/cred/static/templates/provider_roster_template.xlsx" download>roster template</a>.`) : ""}
        <datalist id="dl-spec">${(L.specialties || []).map((s) => `<option value="${esc(s)}">`).join("")}</datalist>`;
    },
    7() {
      const sel = get("payers.selected") || {};
      const states = [...new Set((get("locations") || []).map((l) => l.state).filter(Boolean))];
      const cat = payerCatalog && payerStates === states.join(",") ? payerCatalog : null;
      if (!cat && states.length) loadPayers(states);
      const groups = cat ? cat.states.map((st) => `<div class="pstate"><h3>${esc(st.name)}</h3>${st.groups.map((g) => `<details ${g.group === "Government" ? "open" : ""}><summary>${esc(g.group)} <span class="muted">(${g.payers.length})</span></summary><div class="plist">
          ${g.payers.map((p) => `<label class="pitem"><input type="checkbox" data-payer="${esc(p.key)}" data-pname="${esc(p.name)}" data-pgroup="${esc(g.group)}" data-pstate="${esc(st.state)}" data-pid="${esc(p.stedi_payer_id || "")}" ${sel[p.key] ? "checked" : ""}> ${esc(p.name)}${p.note ? `<span class="hint">${esc(p.note)}</span>` : ""}</label>`).join("")}</div></details>`).join("")}</div>`).join("")
        : `<p class="muted">${states.length ? "Loading insurance plans for " + esc(states.join(", ")) + "…" : "Add your practice location (the ZIP is enough) in Practice &amp; locations to see plans."}</p>`;
      const chosen = Object.entries(sel).map(([k, p]) => `<div class="pchosen" data-field="payers.in_network.${esc(k)}"><div><b>${esc(p.name)}</b> <span class="muted">${esc(p.group || "")}</span></div>
          <div class="chips small">${[["yes", "Already in network"], ["no", "Not yet"], ["unsure", "Not sure"]].map(([v, lab]) => `<button type="button" class="chip" data-innet="${esc(k)}" data-val="${v}" aria-pressed="${p.in_network === v}">${lab}</button>`).join("")}
          <button class="btn-link" type="button" data-unpayer="${esc(k)}">Remove</button></div><div class="err" data-err="payers.in_network.${esc(k)}"></div></div>`).join("");
      return `${editBanner()}${eb(7)}<h1>Insurance plans (payers)</h1>
        ${note(`Pick every plan you want your group and providers enrolled with. ${get("situation.medicare") === "Y" ? "Medicare is enrolled through PECOS; your Medicare contractor is listed under Government. " : ""}${get("situation.medicaid") === "Y" ? "Medicaid managed-care plans need your Medicaid ID first; we'll sequence that for you." : ""}`)}
        <div class="field" data-field="payers.selected"><label>Selected plans (${Object.keys(sel).length})</label>${chosen || '<p class="muted">None yet.</p>'}<div class="err" data-err="payers.selected"></div></div>
        <div class="field"><label for="psearch">Search for another plan</label><input id="psearch" type="search" autocomplete="off" placeholder="Type a plan name, e.g. Aetna"><div id="presults" class="plist"></div></div>
        ${groups}
        ${yn("payers.other", "Any other plans that aren't listed?", "Other plans (one per line)", { area: true, required: false, max: 3000 })}
        ${yn("payers.workers_comp", "Do you want to bill any workers' compensation carriers?", "Workers' compensation carriers (one per line)", { area: true, required: false, max: 1000 })}`;
    },
    8() {
      const errs = S.errors || {};
      const n = Object.keys(errs).length;
      const byStep = {};
      Object.keys(errs).forEach((k) => { const s = stepOf(k); (byStep[s] = byStep[s] || []).push(errs[k]); });
      const m = S.masks || {};
      const b = A.business || {}, si = A.situation || {}, pr = A.practice || {}, bk = A.banking || {};
      const own = (A.owners?.list || []).slice(0, +A.owners?.count || 0);
      const lab = (v) => (L.labels || {})[v] || v || "—";
      const rows = {
        1: [["Contact", `${A.contact?.name || ""} · ${A.contact?.email || ""} · ${A.contact?.phone || ""}`], ["Situation", lab(si.kind)], ["Medicare / Medicaid", `${lab(si.medicare)} / ${lab(si.medicaid)}`], ["Group NPI", b.npi_status === "have" ? b.type2_npi : lab(b.npi_status)]],
        2: [["Legal name", b.legal_name], ["TIN / EIN", m["business.tin"] || (si.ein_registered === "N" ? "Not yet registered" : "—")], ["Entity", lab(b.entity_type)], ["DBA", b.dba_yn === "Y" ? b.dba_name : lab(b.dba_yn)], ["Opening date", fmtDate(b.opening_date)]],
        3: own.map((o, i) => [`Owner ${i + 1}`, `${o.name || ""} · ${o.pct || "?"}% · SSN ${m[`owners.${o.uid}.ssn`] || "—"}`]),
        4: [["Locations", pr.location_count], ...(A.locations || []).slice(0, { "1": 1, "2": 2, "3": 3, "4": 4, "5+": 4 }[pr.location_count] || 0).map((l, i) => [`Location ${i + 1}`, `${l.street1 || ""}, ${l.city || ""}, ${l.state || ""} ${l.zip || ""}`])],
        5: [["Bank", `${bk.bank_name || ""} · ${bk.account_name || ""}`], ["Routing / account", `${m["banking.routing"] || "—"} / ${m["banking.account"] || "—"}`]],
        6: (A.providers?.list || []).map((p, i) => [`Provider ${i + 1}`, `${p.first || ""} ${p.last || ""}, ${p.credentials || ""} · NPI ${p.npi || ""}`]),
        7: Object.values(A.payers?.selected || {}).map((p) => [p.name, lab(p.in_network)]),
      };
      const block = (s) => `<div class="review-sec"><div class="review-head"><h3>${rank(s)}. ${STEPS[s]}</h3>${byStep[s] ? `<span class="pill bad">${byStep[s].length} to fix</span>` : '<span class="pill ok">Complete</span>'}<button class="btn-link" type="button" data-goto="${s}">Edit</button></div>
        <dl class="kv">${(rows[s] || []).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v || "—")}</dd>`).join("")}</dl>
        ${byStep[s] ? `<div class="err-list"><ul>${byStep[s].slice(0, 8).map((e) => `<li>${esc(e)}</li>`).join("")}${byStep[s].length > 8 ? `<li>…and ${byStep[s].length - 8} more</li>` : ""}</ul></div>` : ""}</div>`;
      return `${editBanner()}<p class="eyebrow">Almost done</p><h1>Review & ${S.status === "editing" ? "resubmit" : "submit"}</h1>
        ${n ? `<div class="err-list"><b>${n} answer${n > 1 ? "s" : ""} still need attention.</b> Use Edit to jump to each section.</div>` : `<div class="callout ok">Everything is complete. 🎉</div>`}
        ${clarPanel()}
        ${ORDER.map(block).join("")}
        <div class="btn-row"><button class="btn btn-primary" type="button" id="submit" ${n ? "disabled" : ""}>${S.status === "editing" ? "Resubmit" : "Submit"}</button></div>
        <p class="mt"><span class="hipaa">🛡️ Sensitive numbers are encrypted · private uploads</span></p>
        ${paySection()}`;
    },
    9() {
      return `<div class="center"><div class="emoji">✅</div><h1>Thank you! Your credentialing form is ${S.edit_count ? "updated" : "submitted"}.</h1>
        <p class="lead">Your PPS credentialing team will verify everything and start your enrollments. We'll contact you if anything else is needed. We will never ask you to email a password.</p>
        <p class="muted">Submitted ${esc(new Date(S.submitted_at || Date.now()).toLocaleString())}</p>
        <div class="btn-row center-row"><button class="btn btn-ghost" type="button" id="edit">Edit my answers</button></div>
        <p class="hint">Need to change something? Click Edit. Your changes are tracked and your team is notified when you resubmit.</p></div>
        ${paySection()}`;
    },
  };
  const PREFIX = [["contact.", 1], ["situation.", 1], ["business.npi_status", 1], ["business.type2_npi", 1], ["business.", 2], ["uploads.ein_letter", 2], ["uploads.dba_proof", 2], ["uploads.business_license", 2], ["uploads.w9", 2],
    ["owners.", 3], ["signer.", 3], ["office_manager.", 3], ["practice.", 4], ["locations.", 4], ["uploads.lease", 4], ["uploads.address_file", 4],
    ["coverage.", 5], ["banking.", 5], ["uploads.clia_cert", 5], ["uploads.gl_coi", 5], ["uploads.wc_coi", 5], ["uploads.eft_doc", 5],
    ["providers.", 6], ["uploads.provider_", 6], ["payers.", 7]];
  const stepOf = (p) => (PREFIX.find(([x]) => p.startsWith(x)) || [0, 0])[1];
  function fmtDate(iso) { if (!iso) return "—"; const [y, m, d] = iso.split("-"); return `${m}-${d}-${y}`; }

  async function loadPayers(states) {
    const key = states.join(",");
    if (loadPayers.pending === key) return;
    loadPayers.pending = key;
    try { payerCatalog = await api("GET", `/payers?states=${encodeURIComponent(key)}`); payerStates = key; if (step === 7) render(true); }
    catch (e) { toast(e.message); } finally { loadPayers.pending = null; }
  }

  // ----------------------------------------------------------------- render / errors / navigation
  function render(keepScroll) {
    const y = window.scrollY;
    $("#card").innerHTML = views[step]();
    $("#step-name").textContent = STEPS[step];
    $("#step-count").textContent = step >= 1 && step <= 7 ? `Section ${rank(step)} of ${ORDER.length}` : "";
    paintProgress();
    $("#nav").classList.toggle("hidden", step === DONE);
    $("#back").style.visibility = step === 0 ? "hidden" : "visible";
    $("#next").textContent = step === 0 ? "Let's start" : step === LAST ? "Review" : "Next";
    $("#next").classList.toggle("hidden", step === REVIEW);
    $("#later").classList.toggle("hidden", step >= REVIEW);
    refreshErrors();
    window.scrollTo(0, keepScroll ? y : 0);
  }
  function refreshErrors() {
    document.querySelectorAll("[data-err]").forEach((el) => {
      const p = el.dataset.err, m = errOf(p), show = m && shownErr.has(stepOf(p));
      el.textContent = show ? m : "";
      el.closest(".field, .hrow, .pchosen")?.classList.toggle("has-err", !!show);
    });
  }
  async function go(to) {
    if (busy) return;
    busy = true;
    try {
      dirty = true; await saveNow();
      if (rank(to) > rank(step) && step >= 1 && step <= 7) {
        const bad = Object.keys(S.errors || {}).filter((k) => stepOf(k) === step);
        if (bad.length && !shownErr.has(step)) {
          shownErr.add(step); refreshErrors();
          const el = document.querySelector(`[data-field="${CSS.escape(bad[0])}"]`);
          if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
          toast(`${bad.length} answer${bad.length > 1 ? "s" : ""} on this page still need attention. Click Next again to continue and finish later.`);
          return;
        }
      }
      step = Math.max(0, Math.min(REVIEW, to));
      const d = await api("GET", ""); absorb(d, true);
      if (step === REVIEW) [1, 2, 3, 4, 5, 6, 7].forEach((s) => shownErr.add(s));
      render();
      if (go.anchor) { const el = document.getElementById(go.anchor); go.anchor = null; if (el) el.scrollIntoView({ behavior: "smooth", block: "start" }); }
    } catch (e) { toast(e.message); } finally { busy = false; }
  }
  function toast(msg) { const t = document.createElement("div"); t.className = "toast"; t.textContent = msg; document.body.appendChild(t); setTimeout(() => t.remove(), 3600); }

  async function npiLookup(btn) {
    const path = btn.dataset.npi, npi = (get(path) || "").replace(/\D/g, "");
    const out = document.getElementById("npi-" + fid(path));
    if (npi.length !== 10) return toast("Enter the 10-digit NPI first.");
    btn.disabled = true;
    try {
      const d = await api("GET", `/npi/${npi}`);
      if (d.result !== "found") { if (out) out.textContent = d.result === "not_found" ? "Not found in the NPPES registry. Please double-check the number." : "Registry lookup unavailable right now."; return; }
      if (btn.dataset.prov !== undefined) {
        const p = `providers.list.${btn.dataset.prov}`;
        if (d.enumeration_type !== "NPI-1") { if (out) out.textContent = "That's an organization (Type 2) NPI. Enter the provider's individual NPI."; return; }
        if (!get(p + ".first")) set(p + ".first", d.first.charAt(0) + d.first.slice(1).toLowerCase());
        if (!get(p + ".last")) set(p + ".last", d.last.charAt(0) + d.last.slice(1).toLowerCase());
        if (!get(p + ".credentials") && (L.credentials || []).includes(d.credential)) set(p + ".credentials", d.credential);
        if (!get(p + ".taxonomy")) set(p + ".taxonomy", d.taxonomy_code);
        if (!get(p + ".specialty") && d.taxonomy_desc) set(p + ".specialty", d.taxonomy_desc);
        const lic = get(p + ".licenses") || [];
        if (d.license_state && d.license_number && !(lic[0] && (lic[0].state || lic[0].number))) set(p + ".licenses", [{ state: d.license_state, number: d.license_number, type: "", exp: "" }, ...lic.slice(1)]);
        dirty = true; await saveNow(); render(true);
        toast(`Found ${d.name}. Filled what was blank.`);
      } else {
        if (d.enumeration_type !== "NPI-2") { if (out) out.textContent = `NPPES: ${d.name} is an individual NPI. Please enter the group (organization, Type 2) NPI.`; return; }
        const filled = [];
        const fill = (path, v, label) => { if (v && !get(path)) { set(path, v); if (label && !filled.includes(label)) filled.push(label); } };
        fill("business.legal_name", d.organization_name ? d.organization_name.replace(/\b\w+/g, (w) => /^(LLC|PLLC|PC|PA|INC|LLP|MD|DO)$/i.test(w) ? w.toUpperCase() : w.charAt(0) + w.slice(1).toLowerCase()) : "", "legal name");
        fill("business.specialty", d.taxonomy_desc, "specialty");
        const loc = d.location || {};
        fill("practice.phone", loc.phone, "phone");
        if (loc.fax && !get("practice.fax")) fill("practice.fax", loc.fax, "fax");
        if (loc.street1) {
          const l0 = (get("locations") || [])[0] || {};
          if (!l0.street1 && !l0.zip) {
            const locs = get("locations") || []; locs[0] = { ...l0, street1: loc.street1, street2: loc.street2 || "", city: loc.city, state: loc.state, zip: loc.zip };
            set("locations", locs); if (!get("practice.location_count")) set("practice.location_count", "1"); filled.push("practice address");
          }
        }
        dirty = true; await saveNow(); render(true);
        const o2 = document.getElementById("npi-" + fid(path));
        if (o2) o2.textContent = `✓ NPI Registry: ${d.name} · ${d.taxonomy}${filled.length ? ` · filled ${filled.join(", ")}` : ""}`;
        if (filled.length) toast(`Found ${d.name}. Filled ${filled.join(", ")}.`);
      }
    } catch (e) { toast(e.message); } finally { btn.disabled = false; }
  }

  document.addEventListener("input", (ev) => {
    const el = ev.target;
    if (el.dataset.path) { set(el.dataset.path, el.value); queueSave(); if (/\.(home_)?zip$/.test(el.dataset.path)) zipAutofill(el.dataset.path, el.value); }
    else if (el.dataset.recapnote) { recapNote = el.value; clearTimeout(recapTimer); recapTimer = setTimeout(() => saveRecap("N", recapNote), 900); }
    else if (el.dataset.sens) { if (el.value.trim()) SENS[el.dataset.sens] = el.value; else delete SENS[el.dataset.sens]; queueSave(); }
    else if (el.id === "psearch") searchPayers(el.value);
    else if (el.dataset.clar) { CLAR[el.dataset.clar] = el.value; clearTimeout(clarTimer); clarTimer = setTimeout(() => saveClar(false), 900); }
  });
  let searchTimer = null;
  function searchPayers(q) {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(async () => {
      const box = $("#presults"); if (!box) return;
      if (q.trim().length < 2) { box.innerHTML = ""; return; }
      try {
        const d = await api("GET", `/payer-search?q=${encodeURIComponent(q.trim())}`);
        const sel = get("payers.selected") || {};
        box.innerHTML = d.results.map((p) => `<label class="pitem"><input type="checkbox" data-payer="${esc(p.key)}" data-pname="${esc(p.name)}" data-pgroup="Added by you" data-pstate="${esc((p.states || []).join(","))}" data-pid="${esc(p.stedi_payer_id)}" ${sel[p.key] ? "checked" : ""}> ${esc(p.name)} <span class="muted">${esc((p.states || []).slice(0, 4).join(", "))}</span></label>`).join("") || '<p class="muted">No match. Add it under "Other plans" below.</p>';
      } catch (e) { toast(e.message); }
    }, 300);
  }
  document.addEventListener("change", async (ev) => {
    const el = ev.target;
    if (el.id === "roster") { set("providers.roster", el.checked); dirty = true; await saveNow(); render(true); return; }
    if (el.dataset.closed) {
      const d = el.dataset.closed; set(`practice.hours.${d}.closed`, el.checked);
      if (el.checked) { set(`practice.hours.${d}.open`, ""); set(`practice.hours.${d}.close`, ""); }
      dirty = true; await saveNow(); render(true); return;
    }
    if (el.dataset.payer) {
      const sel = get("payers.selected") || {};
      if (el.checked) sel[el.dataset.payer] = { name: el.dataset.pname, group: el.dataset.pgroup, states: (el.dataset.pstate || "").split(",").filter(Boolean), stedi_payer_id: el.dataset.pid, in_network: "" };
      else delete sel[el.dataset.payer];
      set("payers.selected", sel); dirty = true; await saveNow(); render(true); return;
    }
    if (el.dataset.upload) {
      const f = el.files[0]; if (!f) return;
      if (f.size > (L.max_upload_mb || 10) * 1048576) return toast("That file is larger than 10 MB.");
      const fd = new FormData(); fd.append("file", f);
      setSave("saving", "Uploading…");
      try {
        dirty = true; await saveNow();
        const q = `kind=${encodeURIComponent(el.dataset.upload)}${el.dataset.ref ? `&ref=${encodeURIComponent(el.dataset.ref)}` : ""}`;
        const d = await api("POST", `/uploads?${q}`, fd, true); absorb(d, false); setSave("saved", "Uploaded"); render(true);
      } catch (e) { setSave("error", "Upload failed"); toast(e.message); el.value = ""; }
    }
  });
  document.addEventListener("click", async (ev) => {
    const t = ev.target.closest("button"); if (!t) return;
    if (t.dataset.choice) { set(t.dataset.choice, t.dataset.val); dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.yn) {
      const p = t.dataset.yn, cur = get(p) || "";
      if (t.dataset.val === "N") { delete YNS[p]; set(p, "N/A"); }
      else { YNS[p] = "Y"; if (isNA(cur)) set(p, ""); }
      dirty = true; await saveNow(); render(true);
      if (t.dataset.val === "Y") { const el = document.getElementById(fid(p)); if (el) el.focus(); }
      return;
    }
    if (t.dataset.roster) { set("providers.roster", t.dataset.roster === "Y"); dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.recap) { await saveRecap(t.dataset.recap, t.dataset.recap === "N" ? (recapNote ?? S.recap?.correction ?? "") : ""); render(true); return; }
    if (t.dataset.pay) return startPay(t);
    if (t.dataset.verify) return verifyAddress(t);
    if (t.dataset.useaddr) return useAddress();
    if (t.dataset.npifind) return npiFind(t);
    if (t.dataset.npigo) return npiGo(t);
    if (t.dataset.npipick) return npiPick(t);
    if (t.dataset.innet) { const sel = get("payers.selected") || {}; if (sel[t.dataset.innet]) sel[t.dataset.innet].in_network = t.dataset.val; dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.unpayer) { const sel = get("payers.selected") || {}; delete sel[t.dataset.unpayer]; dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.goto) return go(+t.dataset.goto);
    if (t.dataset.npi) return npiLookup(t);
    if (t.dataset.delprov) {
      if (!confirm("Remove this provider and anything entered for them?")) return;
      const rows = get("providers.list"); rows.splice(+t.dataset.delprov, 1); dirty = true; await saveNow(); render(true); return;
    }
    if (t.dataset.addlic) { const r = get(`providers.list.${t.dataset.addlic}`); (r.licenses = r.licenses || []).push({}); render(true); return; }
    if (t.dataset.dellic) { const [i, j] = t.dataset.dellic.split(":").map(Number); get(`providers.list.${i}`).licenses.splice(j, 1); dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.unupload) {
      try { const d = await api("DELETE", `/uploads/${t.dataset.unupload}`); absorb(d, false); render(true); } catch (e) { toast(e.message); }
      return;
    }
    switch (t.id) {
      case "saveclar": return saveClar(true);
      case "next": return go(nextOf(step));
      case "back": return go(prevOf(step));
      case "gopay": go.anchor = "pay"; return go(REVIEW);
      case "addprov": { const rows = get("providers.list") || []; if (rows.length < (L.max_providers || 15)) rows.push({ uid: uid(), licenses: [{}] }); set("providers.list", rows); dirty = true; await saveNow(); render(true); return; }
      case "copy": try { await navigator.clipboard.writeText(S.resume_link); toast("Link copied"); } catch { toast("Copy the link shown above"); } return;
      case "later": {
        dirty = true; await saveNow();
        $("#card").insertAdjacentHTML("afterbegin", `<div class="resume" id="later-box"><b>Saved.</b> Come back any time with your private link:<br><code>${esc(S.resume_link)}</code><div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="copy">Copy link</button></div></div>`);
        window.scrollTo(0, 0); return;
      }
      case "edit": {
        t.disabled = true;
        try { const d = await api("POST", "/edit", {}); absorb(d, true); step = 1; setSave("saved", "Editing: changes save automatically"); render(); }
        catch (e) { toast(e.message); t.disabled = false; }
        return;
      }
      case "submit": {
        t.disabled = true;
        try { dirty = true; await saveNow(); const d = await api("POST", "/submit", {}); absorb(d, true); step = DONE; setSave("saved", "Submitted"); render(); }
        catch (e) {
          if (e.status === 422 && e.data) { S.errors = e.data.errors; [1, 2, 3, 4, 5, 6, 7].forEach((s) => shownErr.add(s)); render(true); toast(e.message); }
          else { toast(e.message); t.disabled = false; }
        }
      }
    }
  });
  document.addEventListener("visibilitychange", async () => {
    if (document.hidden) { saveNow(); saveClar(false); return; }
    if ((step === REVIEW || step === DONE) && S.payments) { try { const d = await api("GET", ""); S.payments = d.payments; if (!dirty) render(true); } catch { /* ignore */ } }
  });

  (async () => {
    try {
      [L, S] = await Promise.all([fetch("/cred/api/lists").then((r) => r.json()), api("GET", "")]);
      A = S.answers;
      step = editable() ? Math.min(S.current_step || 0, REVIEW) : DONE;
      setSave("saved", editable() ? (S.status === "editing" ? "Editing: changes save automatically" : "Your answers save automatically") : "Submitted");
      render();
    } catch (e) { fatal(e.message); }
  })();
})();
