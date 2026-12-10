/* Credentialing Kickoff wizard. The server is the source of truth for validation (errors come back on every save).
   Sensitive values (TIN, SSNs, DOBs, owner and provider home street, bank routing/account) are sent once, stored encrypted, and only
   ever shown back as masks. They are never put in the answers object and never kept after the server accepts them. */
(() => {
  "use strict";
  const KUI = window.KickoffUI;
  const token = decodeURIComponent(location.pathname.split("/").pop());
  const $ = (s, r = document) => r.querySelector(s);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  let STEPS = ["Welcome", "About you", "Business identity", "Owners & officials", "Practice & locations", "Insurance & banking",
    "Providers", "Insurance plans (payers)", "Review & submit", "Submitted"];
  const REVIEW = 8, DONE = 9;
  /* Unified onboarding intake (served at /intake/f/<token>): Section 1 "Customer identity & locations" once, then only the
     products sold on the deal, in order Consulting -> Credentialing -> RCM. The server sends the ordered section list. */
  let IM = null, PH = {};
  /* Section ids (1..7) are stable and stored as current_step; they are SHOWN easiest-first. Answers are keyed by field
     path, never by position, so reordering questions or sections never moves or loses an answer. */
  let ORDER = [1, 4, 7, 2, 3, 5, 6];
  let LAST = ORDER[ORDER.length - 1];
  const inSec = (s) => ORDER.includes(s);
  const rank = (s) => (inSec(s) ? ORDER.indexOf(s) + 1 : s === 0 ? 0 : s);
  const nextOf = (s) => (s === 0 ? ORDER[0] : inSec(s) ? (ORDER[ORDER.indexOf(s) + 1] ?? REVIEW) : REVIEW);
  const prevOf = (s) => (s === REVIEW ? LAST : inSec(s) ? (ORDER[ORDER.indexOf(s) - 1] ?? 0) : 0);
  const PHASE_NAME = { identity: "Customer identity", payment: "First payment", project: "Project created", agreement: "Agreement", consulting: "Consulting", credentialing: "Credentialing", rcm: "Billing (RCM)" };
  /* Onboarding v2: five onboarding steps (purchase, identity, payers, first payment, project created), then project tasks. */
  const V2 = () => !!(IM && IM.flow === "v2");
  const STAGE = {};
  const onbSteps = () => [0, ...ORDER.filter((s) => STAGE[s] === "onboarding")];
  const taskSteps = () => ORDER.filter((s) => STAGE[s] === "project_task");
  const stepLabel = (s) => {
    if (!V2()) return `Section ${rank(s)} of ${ORDER.length}`;
    const o = onbSteps(), t = taskSteps();
    if (o.includes(s)) return `Step ${o.indexOf(s) + 1} of ${o.length}`;
    if (t.includes(s)) return `Project task ${t.indexOf(s) + 1} of ${t.length}`;
    return "";
  };
  const eb = (s) => `<p class="eyebrow">${IM ? esc(PHASE_NAME[PH[s]] || "") + " · " : ""}${stepLabel(s)}</p>`;
  function setupIntake() {
    IM = S.intake || null;
    if (!IM) return;
    ORDER = IM.sections.map((x) => x.id); LAST = ORDER[ORDER.length - 1];
    STEPS = { 0: "Welcome", 8: "Review & submit", 9: "Submitted" }; PH = {};
    IM.sections.forEach((x) => { STEPS[x.id] = x.title; PH[x.id] = x.phase; STAGE[x.id] = x.stage || ""; });
    if (IM.flow === "v2") STEPS[0] = "Confirm your purchase";
  }
  const credSold = () => !IM || IM.cred_sold, rcmSold = () => !!(IM && IM.rcm_sold);
  let ERRSTEP = {};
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
  async function saveNow(opts) {
    clearTimeout(saveTimer);
    if (!dirty || !editable()) return;
    dirty = false;
    const body = { answers: A, step };
    if (opts && opts.skip) body.skip = true;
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
    setupIntake();
    (S.skipped_steps || []).forEach((s) => shownErr.add(+s));
    ERRSTEP = {};
    Object.entries(S.errors_by_step || {}).forEach(([s, ks]) => (ks || []).forEach((k) => { ERRSTEP[k] = +s; }));
    paintProgress();
    refreshErrors();
  }
  /* Easy-to-read completion bar: big percentage, a friendly line and one dot per section (click to jump). */
  function paintProgress() { KUI.paintProgress({ S, order: ORDER, steps: STEPS, step, done100: S.status && !editable() }); }
  function fatal(msg) { $("#nav").classList.add("hidden"); $("#card").innerHTML = `<div class="emoji">🔒</div><h1>${esc(msg)}</h1>`; }

  // ----------------------------------------------------------------- field builders
  const errOf = (p) => (S.errors || {})[p];
  const R = '<span class="req">*</span>';
  const fid = (p) => "f-" + p.replace(/[^a-z0-9]/gi, "-");
  function wrap(path, label, inner, hint, required = true, cls = "") {
    return `<div class="field${cls ? " " + cls : ""}" data-field="${esc(path)}"><label for="${fid(path)}">${label}${required ? R : ""}</label>${inner}${hint ? `<div class="hint">${hint}</div>` : ""}<div class="err" data-err="${esc(path)}"></div></div>`;
  }
  const MUST_MATCH_FIELDS = [
    { path: "banking.account_name", from: "business.legal_name" },
  ];
  let mustMatchPendingSave = false;
  function applyMustMatchPrefill() {
    if (!editable()) return;
    MUST_MATCH_FIELDS.forEach((r) => {
      const src = String(get(r.from) || "").trim();
      const cur = get(r.path);
      if (src && !String(cur || "").trim()) { set(r.path, src); dirty = true; mustMatchPendingSave = true; }
    });
  }
  function text(path, label, o = {}) {
    let v = get(path) ?? "";
    let hint = o.hint;
    if (o.mustMatch) {
      const src = String(get(o.mustMatch) || "").trim();
      hint = hint || `Must match: <b>${esc(src || "your legal business name")}</b>`;
    }
    const attrs = `id="${fid(path)}" data-path="${esc(path)}" type="${o.type || "text"}" ${o.list ? `list="${o.list}"` : ""} ${o.ph ? `placeholder="${esc(o.ph)}"` : ""} ${o.ac ? `autocomplete="${o.ac}"` : 'autocomplete="off"'} ${o.inputmode ? `inputmode="${o.inputmode}"` : ""} maxlength="${o.max || 200}"`;
    const inner = o.area ? `<textarea ${attrs}>${esc(v)}</textarea>` : `<input ${attrs} value="${esc(v)}">`;
    return wrap(o.errPath || path, label, inner, hint, o.required !== false, o.cls || "");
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
  const splitPlans = (text) => String(text || "").split(/[\n,;]+/).map((s) => s.trim()).filter((s) => s && !isNA(s));
  function enrollmentNamesOnFile(providerRow) {
    const seen = new Set(), names = [];
    const add = (n) => { const t = String(n || "").trim(); const k = t.toLowerCase(); if (t && !isNA(t) && !seen.has(k)) { seen.add(k); names.push(t); } };
    const sel = get("payers.selected") || {};
    Object.values(sel).forEach((p) => { if (p && p.in_network === "yes") add(p.name); });
    if (providerRow) splitPlans(providerRow.existing_enrollments).forEach(add);
    (get("providers.list") || []).forEach((pr) => { if (!providerRow) splitPlans(pr && pr.existing_enrollments).forEach(add); });
    splitPlans(get("rcm.payers.in_network_text")).forEach(add);
    (S.known_enrollments || []).forEach((x) => add(typeof x === "string" ? x : (x && x.name)));
    const uid = providerRow && providerRow.uid;
    ((uid && S.provider_enrollments && S.provider_enrollments[uid]) || []).forEach((x) => add(typeof x === "string" ? x : (x && x.name)));
    return names;
  }
  let enrollEdit = {};
  function enrollmentOnFileBlock(path, row, kind) {
    const names = enrollmentNamesOnFile(kind === "provider" ? row : null);
    const raw = kind === "provider" ? (row && row.existing_enrollments) : get("rcm.payers.in_network_text");
    const answered = !!String(raw || "").trim();
    const answeredNo = isNA(raw);
    if (enrollEdit[path] || (!answered && !names.length)) {
      return kind === "provider"
        ? yn(path + ".existing_enrollments", "Is this provider already enrolled with any insurance plans?", "Which plans?", { area: true, required: false, max: 2000 })
        : text("rcm.payers.in_network_text", "Which insurance plans are you in network with today?", { area: true, max: 3000, hint: credSold() ? "Include plans you're already contracted with; the plans to enroll with are in the Credentialing section." : "One per line." });
    }
    const summary = names.length ? `On file: enrolled with ${names.join(", ")}`
      : (answeredNo ? "On file: not enrolled with any insurance plans" : "");
    if (!summary) {
      return kind === "provider"
        ? yn(path + ".existing_enrollments", "Is this provider already enrolled with any insurance plans?", "Which plans?", { area: true, required: false, max: 2000 })
        : text("rcm.payers.in_network_text", "Which insurance plans are you in network with today?", { area: true, max: 3000, hint: credSold() ? "Include plans you're already contracted with; the plans to enroll with are in the Credentialing section." : "One per line." });
    }
    const field = kind === "provider" ? path + ".existing_enrollments" : "rcm.payers.in_network_text";
    return `<div class="field on-file-enroll" data-field="${esc(field)}"><label>${kind === "provider" ? "Insurance enrollments" : "Plans in network today"}</label><p class="on-file-summary">${esc(summary)}</p><button class="btn-link" type="button" data-edit-enroll="${esc(path || "rcm.payers")}">Edit</button></div>`;
  }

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
  const STORED_ENC_MSG = "Encrypted data is already stored and is not displayed. Only edit this field if you need to change it.";
  function secure(spath, label, errPath, o = {}) {
    const m = (S.masks || {})[spath];
    const inner = `<input id="${fid(spath)}" data-sens="${esc(spath)}" type="${o.type || "text"}" autocomplete="off" spellcheck="false" ${o.inputmode ? `inputmode="${o.inputmode}"` : ""} maxlength="${o.max || 20}" value="" placeholder="${esc(m || o.ph || "")}">
      <div class="mask-line" data-mask="${esc(spath)}">${m ? `🔒 <b>${esc(m)}</b>` : ""}</div>`;
    return wrap(errPath, label + ' <span class="lock" title="Encrypted">🔒</span>', inner, m ? STORED_ENC_MSG : (o.hint || "Stored encrypted. Only the last 4 are ever shown."), o.required !== false);
  }
  function updateMask(spath) {
    const m = (S.masks || {})[spath], el = document.querySelector(`[data-mask="${CSS.escape(spath)}"]`);
    if (el) el.innerHTML = m ? `🔒 <b>${esc(m)}</b>` : "";
    const inp = document.querySelector(`[data-sens="${CSS.escape(spath)}"]`);
    if (inp) {
      if (!inp.value) inp.placeholder = m || inp.getAttribute("placeholder") || "";
      const hint = inp.closest(".field")?.querySelector(".hint");
      if (hint && m) hint.textContent = STORED_ENC_MSG;
    }
  }
  function uploadBox(kind, label, hint, ref = "", required = true) {
    const u = (S.uploads || []).find((x) => x.kind === kind && (x.ref || "") === ref);
    const path = "uploads." + kind + (ref ? ":" + ref : "");
    const inner = u
      ? `<div class="upload done"><span>📎</span><span class="fname">${esc(u.name)}</span><span class="muted">${(u.size / 1024).toFixed(0)} KB</span><span class="spacer"></span><button class="btn btn-ghost btn-small" type="button" data-unupload="${u.id}">Remove</button></div>`
      : `<div class="upload"><span>⬆️</span><input type="file" id="${fid(path)}" data-upload="${kind}" data-ref="${esc(ref)}" accept="${(L.allowed_ext || []).join(",")}"><span class="muted">PDF, image, Word, Excel or CSV · up to ${L.max_upload_mb || 10} MB</span></div>`;
    return wrap(path, label, inner, hint, required);
  }
  /* Attestation / disclosure questions (the payer-application health and history questions). Yes/No each; any Yes asks for an explanation. */
  function disclosureBlock(r, p, i) {
    const qs = L.disclosures || [], d = r.disclosures || {};
    const answered = qs.filter((q) => d[q.key]).length, anyYes = qs.some((q) => d[q.key] === "Y");
    return `<h4>Attestation questions</h4>
      <p class="hint">Payers ask every provider these questions. ${answered}/${qs.length} answered.</p>
      ${answered < qs.length ? `<div class="btn-row tight"><button class="btn btn-ghost btn-small" type="button" data-discno="${i}">The answer to every question below is No</button></div>` : ""}
      ${qs.map((q, n) => chips(`${p}.disclosures.${q.key}`, `${n + 1}. ${esc(q.q)}`, YN, { small: true })).join("")}
      ${anyYes ? text(p + ".disclosure_explain", "Please explain each question answered Yes (dates, details, outcome)", { area: true, max: 2000 }) : ""}`;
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
    const all = S.clarifications || [];
    const recs = S.matched_records || [];
    const locs = S.matched_locations || [];
    const qs = all.filter((q) => q.input !== "records" && q.input !== "locations");
    const sel = Array.isArray(get("matched_records_selected")) ? get("matched_records_selected") : [];
    const recOpen = recs.length && !(sel.length);
    const lsel = Array.isArray(get("practice_locations_selected")) ? get("practice_locations_selected") : [];
    const locOpen = locs.length && !(lsel.length) && !String(get("practice_locations_other") || "").trim();
    if (!qs.length && !recs.length && !locs.length) return "";
    const left = qs.filter((q) => q.status !== "answered").length + (recOpen ? 1 : 0) + (locOpen ? 1 : 0);
    const textQs = qs.map((q) => `<div class="field"><label for="clar-${q.id}">${esc(q.question)}</label>${q.context ? `<div class="hint">${esc(q.context)}</div>` : ""}
        <textarea id="clar-${q.id}" data-clar="${q.id}" maxlength="1000" placeholder="Your answer">${esc(CLAR[q.id] ?? q.answer ?? "")}</textarea></div>`).join("");
    return `<div class="callout clar" id="clar"><b>A few details to confirm</b>${left ? ` <span class="pill bad">${left} open</span>` : ' <span class="pill ok">All answered</span>'}
      <p class="hint">We matched what you shared with us during the sales process to public records (like the NPI Registry). A quick answer to each question below helps us get your enrollments right the first time. Your answers save automatically.</p>
      ${KUI.matchedRecordsPanel(S, get("matched_records_selected"))}
      ${KUI.locationChoicesPanel(S, get("practice_locations_selected"), get("practice_locations_other"))}
      ${textQs}
      ${qs.length ? `<div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="saveclar">Save my answers</button></div>` : ""}</div>`;
  }
  async function toggleRecord(npi) {
    let cur = (Array.isArray(get("matched_records_selected")) ? get("matched_records_selected") : []).map(String);
    if (npi === "none") cur = (cur.length === 1 && cur[0] === "none") ? [] : ["none"];
    else {
      cur = cur.filter((x) => x !== "none");
      cur = cur.includes(npi) ? cur.filter((x) => x !== npi) : cur.concat([npi]);
    }
    set("matched_records_selected", cur);
    dirty = true; await saveNow(); render(true);
  }
  async function toggleLocation(id) {
    let cur = (Array.isArray(get("practice_locations_selected")) ? get("practice_locations_selected") : []).map(String);
    cur = cur.includes(id) ? cur.filter((x) => x !== id) : cur.concat([id]);
    set("practice_locations_selected", cur);
    if (id === "other" && !cur.includes("other")) set("practice_locations_other", "");
    dirty = true; await saveNow(); render(true);
    if (id === "other" && cur.includes("other")) { const t = document.getElementById("loc-other"); if (t) t.focus(); }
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
  const longDate = KUI.longDate;
  let recapNote = null, recapTimer = null;
  let purchaseAgree = false;
  const recapPanel = () => KUI.recapPanel(S, { note: recapNote, providerLabel: credSold() ? "Providers to credential" : "Providers" });
  const purchasePanel = () => KUI.purchasePanel(S, { note: recapNote, agree: purchaseAgree, v2: V2() });
  async function saveRecap(confirmed, correction) {
    try { const d = await api("PUT", "/recap-confirm", { confirmed, correction }); absorb(d, false); return true; } catch (e) { toast(e.message); return false; }
  }

  // ----------------------------------------------------------------- invoice & payment section (shared component; quick-pay option)
  const paySection = () => KUI.paySection(S, { project: IM ? "onboarding project" : "credentialing project" });
  const startPay = (btn) => KUI.startPay(btn, api, toast);

  // ----------------------------------------------------------------- lookups (ZIP, address check, NPI search)
  const LCTX = { api: (m, p, b) => api(m, p, b), get: (p) => get(p), set: (p, v) => set(p, v), save: async () => { dirty = true; await saveNow(); },
    render: (k) => render(k), toast: (m) => toast(m), fid: (p) => fid(p), countyPath: (base) => (/^locations\.\d+$/.test(base) ? `${base}.county` : null) };
  const zipAutofill = (path, value) => KUI.zipAutofill(LCTX, path, value);
  let npiLocPendingSave = false;
  function syncPrimaryFromNpi() {
    if (KUI.syncPrimaryLocationFromNpiReview(LCTX, { practiceName: get("business.legal_name") || "", countPath: "practice.location_count" })) npiLocPendingSave = true;
  }
  async function maybeFillPrimaryCounty() {
    if (!(await KUI.fillCountyFromZip(LCTX, "locations.0"))) return;
    dirty = true; await saveNow();
    const el = document.getElementById(fid("locations.0.county"));
    const v = get("locations.0.county") || "";
    if (el) el.value = v;
  }
  const verifyAddress = (btn) => KUI.verifyAddress(LCTX, btn);
  const useAddress = () => KUI.useAddress(LCTX);
  const groupReviewOpts = () => ({ key: "group", kind: "group", reviewPath: "npi_review.group", currentNpi: get("business.type2_npi"), states: L.states || [],
    mirrors: { name: "business.legal_name", street1: "locations.0.street1", street2: "locations.0.street2", city: "locations.0.city", state: "locations.0.state", zip: "locations.0.zip", phone: "practice.phone" } });
  const provReviewOpts = (i) => ({ key: "p" + i, kind: "provider", reviewPath: `npi_review.providers.${i}`, currentNpi: get(`providers.list.${i}.npi`), states: L.states || [],
    mirrors: { first: `providers.list.${i}.first`, last: `providers.list.${i}.last` } });
  const groupReviewBox = () => KUI.npiReviewPanel(get("npi_review.group"), groupReviewOpts());
  const provReviewBox = (i) => KUI.npiReviewPanel((get("npi_review.providers") || [])[i], provReviewOpts(i));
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
  let hoursUndo = null;
  const HOURS_DAYS = [["mon", "Monday"], ["tue", "Tuesday"], ["wed", "Wednesday"], ["thu", "Thursday"], ["fri", "Friday"], ["sat", "Saturday"], ["sun", "Sunday"]];
  function hoursTable() {
    const CW = window.CopyWeekdays;
    const hrs = HOURS_DAYS.map(([d, name]) => {
      const h = get(`practice.hours.${d}`) || {};
      const copy = CW.WEEKDAYS.includes(d)
        ? `<button class="btn-link copy-weekdays" type="button" data-copy-weekdays="${d}" aria-label="Copy ${name}'s hours to Monday through Friday">Copy to weekdays</button>`
        : "";
      return `<div class="hrow" data-field="practice.hours.${d}"><span>${name}</span>
          <input type="time" aria-label="${name} opens" data-path="practice.hours.${d}.open" value="${esc(h.open || "")}" ${h.closed ? "disabled" : ""}>
          <input type="time" aria-label="${name} closes" data-path="practice.hours.${d}.close" value="${esc(h.close || "")}" ${h.closed ? "disabled" : ""}>
          <label class="inline"><input type="checkbox" data-closed="${d}" ${h.closed ? "checked" : ""}> Closed</label>
          ${copy}
          <div class="err" data-err="practice.hours.${d}"></div></div>`;
    }).join("");
    const note = hoursUndo ? `<div class="hours-copied" role="status">Copied to Mon–Fri. <button class="btn-link" type="button" data-undo-weekdays>Undo</button></div>` : "";
    return `<div class="hours" data-field="practice.hours">${hrs}${note}<div class="err" data-err="practice.hours"></div></div>`;
  }
  const editBanner = () => {
    const editing = S.status === "editing" ? `<div class="callout editing">✏️ You're updating a form you already submitted. Every change is recorded for your Continuant Healthcare Solutions team. Click <b>Resubmit</b> on the last page when you're done.</div>` : "";
    const m = S.milestone || {};
    const projectWord = credSold() ? "your credentialing project" : "your project";
    const ms = (IM && m.customer_confirmed_at) ? `<div class="callout ok milestone-banner" id="milestone-ok"><b>Your project has been created.</b> Please continue to complete the required data as soon as possible. The sooner we get the required data, the sooner we can fully complete ${projectWord}.</div>` : "";
    return editing + ms;
  };
  const views = {
    0() {
      const who = S.invited_contact_name ? `, ${esc(S.invited_contact_name.split(" ")[0])}` : "";
      return `${editBanner()}<div class="emoji">👋</div><p class="eyebrow">Credentialing Kickoff</p><h1>Welcome${who}!</h1>
        <p class="lead">This form is designed to start gathering the information needed to complete your project.</p>
        ${recapPanel()}
        ${clarPanel()}
        <p>We start with the quick, click-to-answer questions and save the paperwork for last. Most questions are a simple <b>Yes</b> or <b>No</b>. You don't have to finish in one sitting: answers save automatically, and you can come back with your private link. Nothing is sent to Continuant Healthcare Solutions until you click <b>Submit</b>, and you can still edit after submitting.</p>
        <div class="resume"><b>Your private link</b> (bookmark or copy it to finish later):<br><code id="rl">${esc(S.resume_link)}</code><div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="copy">Copy link</button></div></div>
        <div class="callout privacy"><b>Have these handy:</b> IRS EIN letter (CP575 or 147C), signed W-9, lease for each location, liability insurance certificates, a bank letter or voided check, and for each provider: license, DEA and state CDS certificates, board certification, malpractice certificate, CV, highest-degree diploma, NPI and CAQH ID.</div>
        <div class="callout"><b>We never ask for passwords.</b> Not for CAQH, PECOS, payer websites or your bank. When we need access, we'll ask you to grant it to Continuant Healthcare Solutions directly.</div>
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
        ${get("business.npi_status") === "have" ? `<div class="row-npi">${text("business.type2_npi", "Group NPI (Type 2)", { inputmode: "numeric", max: 10, hint: "We'll fill in your practice name, address and phone from the national NPI Registry." })}<button class="btn btn-ghost btn-small" type="button" data-npi="business.type2_npi">Look up &amp; fill</button></div><div class="npi-out" id="npi-${fid("business.type2_npi")}"></div>${groupReviewBox()}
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
        ${text("business.specialty", "Practice specialty", { list: "dl-spec" })}${date("business.opening_date", "Target Date for Practice to Start:", { hint: "The date you opened or plan to open.", cls: "target-start" })}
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
      syncPrimaryFromNpi();
      const cards = (get("locations") || locs).slice(0, n).map((l, i) => {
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
        ${sec("Office hours")}${hoursTable()}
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
        ${text("banking.account_name", "Name on the account", { mustMatch: "business.legal_name" })}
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
          <div class="row-npi">${text(p + ".npi", "Individual NPI (Type 1)", { inputmode: "numeric", max: 10, hint: "Click Look up &amp; fill: name, credentials, specialty, taxonomy and license come from the NPI Registry." })}<button class="btn btn-ghost btn-small" type="button" data-npi="${p}.npi" data-prov="${i}">Look up &amp; fill</button></div><div class="npi-out" id="npi-${fid(p + ".npi")}"></div>${provReviewBox(i)}
          ${r.npi ? "" : `<button class="btn-link" type="button" data-npifind="${i}">Don't know the NPI? Search by name</button><div id="npifind-${i}"></div>`}
          <div class="row-3">${text(p + ".first", "First name")}${text(p + ".last", "Last name")}${select(p + ".credentials", "Degree / credentials", creds)}</div>
          <div class="row-2">${text(p + ".specialty", "Specialty", { list: "dl-spec" })}${text(p + ".taxonomy", "Taxonomy code", { required: false, hint: "Filled from NPPES when you look up the NPI." })}</div>
          <div class="row-3">${text(p + ".email", "Provider email", { type: "email", hint: "The provider's own email, not the office manager's." })}${text(p + ".phone", "Phone", { type: "tel", required: false })}${date(p + ".start_date", "Effective date with your group")}</div>
          <h4>Quick questions</h4>
          ${chips(p + ".gender", "Gender", opt("provider.gender"), { small: true })}
          ${chips(p + ".midlevel", "Is this a midlevel provider (NP, PA, CNM, CRNA, etc.)?", YN, { small: true })}
          ${r.midlevel === "Y" ? text(p + ".supervising_physician", "Supervising / collaborating physician", { required: false, hint: "Only if your state or the payers require one." }) : ""}
          ${chips(p + ".practice_locations", "How many of your locations will this provider see patients at?", opt("provider.locations"), { small: true })}
          ${r.practice_locations === "loc_some" ? text(p + ".practice_locations_detail", "Which locations?", { area: true, max: 2000 }) : ""}
          ${chips(p + ".covering_yn", "Does this provider have a covering physician?", opt("provider.covering_yn"), { small: true, hint: "Choose Not applicable if your state or specialty doesn't require one." })}
          ${r.covering_yn === "Y" ? text(p + ".covering_name", "Covering physician's name") : ""}
          <h4>Personal details</h4>
          <div class="row-2">${secure(`providers.${r.uid}.dob`, "Date of birth", p + ".dob", { type: "date", max: 10, hint: "Encrypted. Only the birth year is shown back." })}${secure(`providers.${r.uid}.ssn`, "SSN", p + ".ssn", { inputmode: "numeric", ph: "123-45-6789", max: 11 })}</div>
          <div class="row-3">${text(p + ".birth_city", "City of birth")}${text(p + ".birth_state", "State of birth", { required: false, hint: "If born in the US." })}${text(p + ".birth_country", "Country of birth", { ph: "United States" })}</div>
          <div class="row-3">${zipField(p + ".home_zip", "Home ZIP")}${text(p + ".home_city", "Home city")}${stateSel(p + ".home_state", "Home state")}</div>
          ${secure(`providers.${r.uid}.home_street`, "Home street address", p + ".home_street", { max: 120, hint: "Encrypted. Never shown back in full." })}
          <h4>State licenses</h4>${lic}<div class="err" data-err="${p}.licenses"></div><button class="btn btn-ghost btn-small" type="button" data-addlic="${i}">+ Add another state license</button>
          ${uploadBox("provider_license", "Professional license (or license verification report)", "", r.uid)}
          <h4>DEA, CDS & board certification</h4>
          ${chips(p + ".dea_yn", "DEA registration?", opt("provider.dea_yn"), { small: true })}
          ${r.dea_yn === "Y" ? `<div class="row-3">${text(p + ".dea_number", "DEA number", { max: 9 })}${stateSel(p + ".dea_state", "DEA state", { required: false })}${date(p + ".dea_exp", "Expires")}</div>${uploadBox("provider_dea", "DEA certificate", "", r.uid)}` : ""}
          ${chips(p + ".cds_yn", "State CDS (controlled dangerous substances) registration?", opt("provider.cds_yn"), { small: true, hint: "Choose Not applicable if it isn't required for this specialty or state." })}
          ${r.cds_yn === "Y" ? `<div class="row-3">${text(p + ".cds_number", "CDS number", { max: 40 })}${stateSel(p + ".cds_state", "CDS state")}${date(p + ".cds_exp", "Expires")}</div>${uploadBox("provider_cds", "State CDS certificate", "", r.uid)}` : ""}
          ${chips(p + ".board", "Board certified?", opt("provider.board"), { small: true })}
          ${r.board === "Y" ? `<div class="row-2">${text(p + ".board_name", "Certifying board")}${date(p + ".board_exp", "Expires", { required: false })}</div>${uploadBox("provider_board", "Board certification", "", r.uid)}` : ""}
          <h4>CAQH ProView</h4>
          ${chips(p + ".caqh_status", "CAQH ProView profile", opt("provider.caqh_status"))}
          ${["active", "needs_update"].includes(r.caqh_status) ? `${text(p + ".caqh_id", "CAQH ID", { inputmode: "numeric", max: 9 })}
            ${chips(p + ".caqh_access", "Has Continuant Healthcare Solutions been granted access to this CAQH profile?", YN, { small: true })}
            ${r.caqh_access === "N" ? text(p + ".caqh_login_holder", "Who holds the CAQH login?", { hint: "Just the person's name or role. Please don't send the password; we'll ask them to grant Continuant Healthcare Solutions access." }) : ""}` : ""}
          <h4>Medicare</h4>
          ${chips(p + ".pecos_access", "Can Continuant Healthcare Solutions access this provider in PECOS (I&A surrogacy)?", opt("provider.pecos_access"), { small: true })}
          ${yn(p + ".medicare_ptan", "Does this provider already have a Medicare PTAN?", "Existing Medicare PTAN", { required: false })}
          <h4>Malpractice insurance</h4>
          ${yn(p + ".mal_carrier", "Does this provider have their own malpractice policy?", "Malpractice carrier", { noHint: "OK: we'll note they're covered under the group policy." })}
          ${!isNA(r.mal_carrier) && r.mal_carrier ? `<div class="row-2">${text(p + ".mal_policy", "Policy number", { required: false })}${text(p + ".mal_limits", "Limits", { required: false, ph: "1M/3M" })}</div>
          ${date(p + ".mal_exp", "Expires", { required: false })}` : ""}
          ${uploadBox("provider_coi", "Malpractice certificate of insurance", "", r.uid)}
          <h4>Education & history</h4>
          ${uploadBox("provider_cv", "CV / resume", "List employment and education with dates as MM/YY - MM/YY.", r.uid)}
          ${uploadBox("provider_diploma", "Highest-degree diploma", "Proof of the highest degree earned. Example: a cardiologist attaches the MD/DO diploma; an LCSW attaches the LCSW diploma.", r.uid)}
          ${text(p + ".education", "Professional school, degree and graduation year", { area: true, max: 2000 })}
          ${yn(p + ".training", "Did this provider complete a residency, fellowship or supervised training?", "Residency / fellowship / supervised training", { area: true, required: false, max: 2000 })}
          ${yn(p + ".hospitals", "Does this provider have hospital privileges?", "Hospital privileges", { area: true, required: false, max: 2000 })}
          ${yn(p + ".gaps", "Any gap over 6 months in work history in the last 5 years?", "Please explain the gap(s)", { area: true, max: 2000 })}
          ${enrollmentOnFileBlock(p, r, "provider")}
          ${disclosureBlock(r, p, i)}</div>`;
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
      const groups = cat ? cat.states.map((st) => `<div class="pstate"><h3>${esc(st.name)}</h3>${st.groups.map((g) => `<section class="pgroup"><h4>${esc(g.group)} <span class="muted">(${g.payers.length})</span></h4><div class="plist">
          ${g.payers.map((p) => `<label class="pitem"><input type="checkbox" data-payer="${esc(p.key)}" data-pname="${esc(p.name)}" data-pgroup="${esc(g.group)}" data-pstate="${esc(st.state)}" data-pid="${esc(p.stedi_payer_id || "")}" ${sel[p.key] ? "checked" : ""}> ${esc(p.name)}${p.note ? `<span class="hint">${esc(p.note)}</span>` : ""}</label>`).join("")}</div></section>`).join("")}</div>`).join("")
        : `<p class="muted">${states.length ? "Loading insurance plans for " + esc(states.join(", ")) + "…" : (IM ? "Add your primary clinic address (the ZIP is enough) in Identity basics to see plans." : "Add your practice location (the ZIP is enough) in Practice &amp; locations to see plans.")}</p>`;
      const chosen = Object.entries(sel).map(([k, p]) => `<div class="pchosen" data-field="payers.in_network.${esc(k)}"><div><b>${esc(p.name)}</b> <span class="muted">${esc(p.group || "")}</span></div>
          <div class="chips small">${[["yes", "Already in network"], ["no", "Not yet"], ["unsure", "Not sure"]].map(([v, lab]) => `<button type="button" class="chip" data-innet="${esc(k)}" data-val="${v}" aria-pressed="${p.in_network === v}">${lab}</button>`).join("")}
          <button class="btn-link" type="button" data-unpayer="${esc(k)}">Remove</button></div><div class="err" data-err="payers.in_network.${esc(k)}"></div></div>`).join("");
      const cap = (S.recap && S.recap.payer_count) ? +S.recap.payer_count : 0;
      const nSel = Object.keys(sel).length;
      const nTot = payerCount();
      const title = V2() ? "Choose your payers" : cap ? `Select ${cap} Payers` : "Insurance plans (payers)";
      const aeName = (S.project && S.project.ae_name) || "";
      const capBox = V2() && cap ? `<div class="payer-cap ${nTot >= cap ? "full" : ""}" id="payer-cap" role="status"><b class="pc-count">${nTot} of ${cap} selected</b>
          <span>Your signed agreement includes <b>${cap}</b> payer${cap === 1 ? "" : "s"}.${nTot >= cap ? ` You've reached that number. To add more, contact your Account Executive${aeName ? " (" + esc(aeName) + ")" : ""}.` : ""}</span></div>` : "";
      const over = V2() ? ((cap && nTot > cap) ? `<div class="callout payer-over" role="status">You've selected ${nTot} payers, more than the ${cap} in your agreement. Remove ${nTot - cap} to continue, or contact your Account Executive to add more payers to your agreement.</div>` : "") : (cap && nSel > cap) ? `<div class="callout payer-over" role="status">You've selected ${nSel} plans, more than the ${cap} payers in your proposal. You can keep these; we'll follow up about the difference.</div>` : "";
      const topN = cap || 10;
      const mode = get("payers.mode") || (nSel ? "know" : "");
      const rec = get("payers.recommendation") || {};
      const recRows = (rec.results || []);
      const recBox = mode !== "analyze" ? "" : `<div class="payer-recs" data-field="payers.recommendation">
          <div class="btn-row"><button class="btn btn-primary btn-small" type="button" data-payerrecs="1">${recRows.length ? "Re-run recommendations" : "Make Recommendations"}</button>
          ${recRows.length ? `<button class="btn btn-ghost btn-small" type="button" data-payerrecs-all="1">Accept all ${recRows.length}</button>` : ""}</div>
          <div class="err" data-err="payers.recommendation"></div>
          ${recRows.length ? `<p class="hint">Top ${recRows.length} for ${esc(rec.inputs.county)}, ${esc(rec.inputs.state)}${rec.inputs.specialty ? " · " + esc(rec.inputs.specialty) : ""} (${esc(rec.inputs.profile_label || "")}). Check the ones you want; they're added to your selected plans below.</p>
          <table class="payer-rec-table"><thead><tr><th></th><th>#</th><th>Payer</th><th>Type</th><th>Covered lives in your county</th><th>Why</th></tr></thead><tbody>
          ${recRows.map((r) => `<tr><td><input type="checkbox" aria-label="Select ${esc(r.name)}" data-payer="${esc(r.key)}" data-pname="${esc(r.name)}" data-pgroup="${esc("Recommended · " + r.type)}" data-pstate="${esc(rec.inputs.state)}" data-pid="${esc(r.stedi_payer_id || "")}" ${sel[r.key] ? "checked" : ""}></td>
            <td>${r.rank}</td><td><b>${esc(r.name)}</b></td><td>${esc(r.type)}</td>
            <td>${Number(r.lives).toLocaleString()}${r.estimate ? ' <span class="pill">estimate</span>' : ""}<div class="hint">${esc(r.source)} (${esc(r.year)})${r.estimate ? "<br>" + esc(r.basis) : ""}</div></td>
            <td>${esc(r.reason)}</td></tr>`).join("")}</tbody></table>
          <p class="hint">${esc(rec.method || "")} Sources: ${(rec.sources || []).map((s) => `<a href="${esc(s.url)}" target="_blank" rel="noopener">${esc(s.name)} (${esc(s.period)})</a>`).join("; ")}.</p>` : `<p class="muted">We'll rank payers by how many covered people they have in your county, using public CMS and Census data, your practice address and your specialty.</p>`}</div>`;
      return `${editBanner()}${eb(7)}<h1>${title}</h1>
        ${capBox}
        ${note(`${payerCap() ? `Pick up to ${payerCap()} plans you want your group and providers enrolled with.` : "Pick every plan you want your group and providers enrolled with."} ${get("situation.medicare") === "Y" ? "Medicare is enrolled through PECOS; your Medicare contractor is listed under Government. " : ""}${get("situation.medicaid") === "Y" ? "Medicaid managed-care plans need your Medicaid ID first; we'll sequence that for you." : ""}`)}
        ${chips("payers.mode", "How would you like to choose your payers?", [["know", "I know which payers I want"], ["analyze", `Analyze the top ${topN} payers for your specialty in your area`]])}
        ${IM && mode === "analyze" ? text("business.specialty", "Practice specialty", { list: "dl-spec", hint: "Used to rank payers for your specialty (payer selection now comes before Practice identity). You can change it there later." }) + `<datalist id="dl-spec">${(L.specialties || []).map((s) => `<option value="${esc(s)}">`).join("")}</datalist>` : ""}
        ${recBox}
        <div class="field" data-field="payers.selected"><label>Selected plans (${nSel})${cap ? ` <span class="muted payer-progress">Selected ${nSel} of ${cap}</span>` : ""}</label>${chosen || '<p class="muted">None yet.</p>'}${over}<div class="err" data-err="payers.selected"></div></div>
        ${mode ? `<div class="field"><label for="psearch">${mode === "analyze" ? "Add other plans" : "Search for another plan"}</label><input id="psearch" type="search" autocomplete="off" placeholder="Type a plan name, e.g. Aetna"><div id="presults" class="plist"></div></div>
        ${groups}` : ""}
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
        1: [["Contact", `${A.contact?.name || ""} · ${A.contact?.email || ""} · ${A.contact?.phone || ""}`], ["Situation", lab(si.kind)], ["Medicare / Medicaid", `${lab(si.medicare)} / ${lab(si.medicaid)}`], ["Group NPI", b.npi_status === "have" ? b.type2_npi : lab(b.npi_status)], ["NPI Registry", KUI.formatNpiReviewSummary(get("npi_review.group"))]],
        2: [["Legal name", b.legal_name], ["TIN / EIN", m["business.tin"] || (si.ein_registered === "N" ? "Not yet registered" : "—")], ["Entity", lab(b.entity_type)], ["DBA", b.dba_yn === "Y" ? b.dba_name : lab(b.dba_yn)], ["Target Date for Practice to Start", fmtDate(b.opening_date)]],
        3: own.map((o, i) => [`Owner ${i + 1}`, `${o.name || ""} · ${o.pct || "?"}% · SSN ${m[`owners.${o.uid}.ssn`] || "—"} · DOB ${m[`owners.${o.uid}.dob`] || "—"}`]),
        4: [["Locations", pr.location_count], ...(A.locations || []).slice(0, { "1": 1, "2": 2, "3": 3, "4": 4, "5+": 4 }[pr.location_count] || 0).map((l, i) => [`Location ${i + 1}`, `${l.street1 || ""}, ${l.city || ""}, ${l.state || ""} ${l.zip || ""}`])],
        5: [["Bank", `${bk.bank_name || ""} · ${bk.account_name || ""}`], ["Routing / account", `${m["banking.routing"] || "—"} / ${m["banking.account"] || "—"}`]],
        6: (A.providers?.list || []).map((p, i) => [`Provider ${i + 1}`, `${p.first || ""} ${p.last || ""}, ${p.credentials || ""} · NPI ${p.npi || ""} · SSN ${m[`providers.${p.uid}.ssn`] || "—"} · DOB ${m[`providers.${p.uid}.dob`] || "—"}`]),
        7: [...(A.payers?.mode ? [["How payers were chosen", A.payers.mode === "analyze" ? `Analyzed top payers for ${A.payers.recommendation?.inputs?.county || "your area"}` : "Customer knew which payers they wanted"]] : []),
          ...Object.values(A.payers?.selected || {}).map((p) => [p.name, lab(p.in_network)])],
      };
      const block = (s) => `<div class="review-sec"><div class="review-head"><h3>${rank(s)}. ${STEPS[s]}</h3>${byStep[s] ? `<span class="pill bad">${byStep[s].length} to fix</span>` : '<span class="pill ok">Complete</span>'}<button class="btn-link" type="button" data-goto="${s}">Edit</button></div>
        <dl class="kv">${(rows[s] || []).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v || "—")}</dd>`).join("")}</dl>
        ${byStep[s] ? `<div class="err-list"><ul>${byStep[s].slice(0, 8).map((e) => `<li>${esc(e)}</li>`).join("")}${byStep[s].length > 8 ? `<li>…and ${byStep[s].length - 8} more</li>` : ""}</ul></div>` : ""}</div>`;
      return `${editBanner()}<p class="eyebrow">Almost done</p><h1>Review & ${S.status === "editing" ? "resubmit" : "submit"}</h1>
        ${stillNeededBanner().head}
        ${clarPanel()}
        ${ORDER.map(block).join("")}
        <div class="btn-row"><button class="btn btn-primary" type="button" id="submit" ${stillNeededBanner().disabled ? "disabled" : ""}>${S.status === "editing" ? "Resubmit" : "Submit"}</button></div>
        <p class="mt"><span class="hipaa">🛡️ Sensitive numbers are encrypted · private uploads</span></p>
        ${paySection()}`;
    },
    9() {
      return `<div class="center"><div class="emoji">✅</div><h1>Thank you! Your credentialing form is ${S.edit_count ? "updated" : "submitted"}.</h1>
        <p class="lead">Your Continuant Healthcare Solutions credentialing team will verify everything and start your enrollments. We'll contact you if anything else is needed. We will never ask you to email a password.</p>
        ${followupThanks()}
        <p class="muted">Submitted ${esc(new Date(S.submitted_at || Date.now()).toLocaleString())}</p>
        <div class="btn-row center-row"><button class="btn btn-ghost" type="button" id="edit">Edit my answers</button></div>
        <p class="hint">Need to change something? Click Edit. Your changes are tracked and your team is notified when you resubmit.</p></div>
        ${paySection()}`;
    },
  };
  // ----------------------------------------------------------------- unified intake views (identity once, then products sold)
  const RCMO = {
    group_type: [["brand_new", "Brand new group"], ["established_cred_billing", "Established group: CHS credentialing and billing"], ["established_billing_only", "Established group: CHS billing only"]],
    YNU: [["Y", "Yes"], ["N", "No"], ["U", "Not sure"]],
    npi_mode: [["group", "Group NPI"], ["individual", "Individual NPI"], ["both", "Both"]],
    timing: [["daily", "Daily"], ["weekly", "Weekly"], ["other", "Other"]],
    focus: [["startup", "Starting a new practice"], ["revenue", "Revenue & collections"], ["compliance", "Compliance & policies"], ["operations", "Operations & workflow"], ["payer_strategy", "Payer contracting strategy"], ["other", "Something else"]],
  };
  const locN = () => ({ "1": 1, "2": 2, "3": 3, "4": 4, "5+": 4 }[get("practice.location_count") || ""] || 0);
  const ownN = () => +get("owners.count") || 0;
  function ensureList(path, n, mk) { const l = get(path) || []; while (l.length < n) l.push(mk()); set(path, l); return l; }
  /* v2 step 2: what was confirmed with external data (NPI Registry match, ZIP lookup). Shows only what the customer entered. */
  function verifyPanel() {
    const st = get("business.npi_status"), rv = get("npi_review.group");
    const npi = st === "need" ? ["info", "Group NPI", "None yet. Your team will apply for one as part of your project."]
      : st === "have" ? (rv && rv.correct === "Y" ? ["ok", "Group NPI", "Confirmed with the NPI Registry"]
        : rv && rv.correct === "N" ? ["warn", "Group NPI", "Doesn't match the NPI Registry. Your team will review it."]
        : rv && rv.found ? ["warn", "Group NPI", "Found in the NPI Registry. Please confirm the match below."]
        : ["todo", "Group NPI", "Enter it and click Look up &amp; fill to check it against the NPI Registry."])
      : ["todo", "Group NPI", "Tell us whether your group has a Type 2 NPI."];
    const l = get("locations.0") || {};
    const addr = l.zip && l.city && l.state ? ["ok", "Primary clinic", `ZIP ${esc(l.zip)} matched to ${esc(l.city)}, ${esc(l.state)}${l.county ? " · " + esc(l.county) + " County" : ""}`]
      : ["todo", "Primary clinic", "Enter the ZIP to look up the city, state and county."];
    const icon = { ok: "✓", warn: "!", todo: "•", info: "i" };
    return `<div class="verify-panel" id="verify-panel"><p class="eyebrow">Checked with external data</p><ul>${[npi, addr].map(([c, k, v]) => `<li class="vp-${c}"><span class="vp-i">${icon[c]}</span><b>${k}</b> <span>${v}</span></li>`).join("")}</ul></div>`;
  }
  /* v2 step 5: the official project. The server creates it when steps 1-4 pass; this page only shows it. */
  function projectView() {
    const m = S.milestone || {}, pj = S.project, prods = (IM && IM.products) || [];
    const LBL = { consulting: "Consulting", credentialing: "Credentialing", rcm: "Revenue cycle management (billing)" };
    if (!m.customer_confirmed_at || !pj) {
      const todo = [];
      if (!m.purchase_confirmed) todo.push([0, m.purchase_flagged ? "We're reviewing the purchase details you flagged. Confirm your purchase once it's resolved." : "Confirm your purchase"]);
      if (!m.identity_basics) todo.push([10, "Finish identity &amp; group information" + ((m.identity_basics_missing || []).length ? `: ${esc(m.identity_basics_missing.slice(0, 4).join(", "))}` : "")]);
      if (m.payers && m.payers.required && !m.payers.done) todo.push([7, m.payers.over ? `Choose no more than ${m.payers.cap} payers` : "Choose your payers"]);
      if (!(m.payment && m.payment.done)) todo.push([16, "Pay or skip the first payment"]);
      return `${editBanner()}${eb(17)}<h1>Almost there</h1>
        <p class="lead">Your project is created as soon as these steps are done:</p>
        <ul class="todo-list">${todo.map(([s, t]) => `<li><button class="btn-link" type="button" data-goto="${s}">${t}</button></li>`).join("") || "<li>Finishing up…</li>"}</ul>`;
    }
    const tasks = taskSteps().map((s) => `<li>${esc(STEPS[s])}</li>`).join("");
    return `${editBanner()}<div class="emoji">🎉</div>${eb(17)}<h1>Your project has been created</h1>
      <div class="project-card" id="project-card">
        <div class="pc-row"><small>Project number</small><b>${esc(pj.project_code)}</b></div>
        <div class="pc-row"><small>Created</small><b>${esc((pj.created_at ? new Date(pj.created_at).toLocaleDateString("en-US", { month: "long", day: "numeric", year: "numeric" }) : ""))}</b></div>
        <div class="pc-row"><small>Services</small><b>${esc(prods.map((p) => LBL[p] || p).join(", "))}</b></div>
        ${pj.ae_name ? `<div class="pc-row"><small>Your Account Executive</small><b>${esc(pj.ae_name)}</b></div>` : ""}
      </div>
      <p class="lead">Your Continuant Healthcare Solutions team has been notified. Each service gets a dedicated Lead, and we'll schedule a 30-minute kickoff call to introduce the team, review your scope of work and timeline, and set expectations.</p>
      ${pj.cc_address ? `<div class="callout"><b>Project email:</b> CC <code>${esc(pj.cc_address)}</code> on emails about this project so they are kept with your project record.</div>` : ""}
      ${tasks ? `<h3>Next: your project tasks</h3><p>These forms give your team the details to do the work. Answers save automatically, and you can finish them anytime.</p><ol class="task-list">${tasks}</ol>` : ""}`;
  }
  const IV = {
    0() {
      const who = S.invited_contact_name ? `, ${esc(S.invited_contact_name.split(" ")[0])}` : "";
      const ps = IM.products || [];
      const handy = ["IRS EIN letter (CP575 or 147C)", "signed W-9"];
      if (ps.includes("credentialing")) handy.push("lease for each location", "liability insurance certificates", "a bank letter or voided check", "for each provider: license, DEA and state CDS certificates, board certification, malpractice certificate, CV, highest-degree diploma, NPI and CAQH ID");
      if (ps.includes("rcm")) handy.push("your billing contacts", "each provider's NPI and Medicare PTAN", "your clearinghouse name (if you use one)");
      return `${editBanner()}<div class="emoji">👋</div><p class="eyebrow">Onboarding${V2() ? " · " + stepLabel(0) + " · Confirm your purchase" : ""}</p><h1>Welcome${who}!</h1>
        ${V2() ? `<p class="lead">One form for everything we're setting up for you: <b>${esc(IM.products_phrase)}</b>. Five short steps make it official. After that, the remaining details are project tasks you can finish anytime.</p>
        <ol class="phase-list v2-steps">
          <li><b>Confirm your purchase</b> <span class="muted">— this page: your project, scope of work and payment terms</span></li>
          <li><b>Identity &amp; group information</b> <span class="muted">— checked against the national NPI Registry and address data</span></li>
          ${IM.cred_sold ? `<li><b>Choose your payers</b> <span class="muted">— up to the number in your agreement</span></li>` : ""}
          <li><b>First payment</b> <span class="muted">(or skip if you don't want the early-pay discount)</span></li>
          <li><b>Your project is created</b> <span class="muted">— your team is assigned and the project tasks open up</span></li>
        </ol>` : `<p class="lead">One form for everything we're setting up for you: <b>${esc(IM.products_phrase)}</b>. First you'll confirm what you purchased, give us a few identity basics, and take care of your first invoice. After that you're officially a customer, and you can finish the rest anytime.</p>
        <ol class="phase-list">
          <li><b>Confirm your purchase</b></li>
          <li><b>Identity basics</b></li>
          <li><b>First payment</b> <span class="muted">(or skip if you don't want the early-pay discount)</span></li>
          <li><b>You're officially onboarded</b> <span class="muted">— then the agreement, remaining details, and your products</span></li>
        </ol>`}
        ${purchasePanel()}
        ${clarPanel()}
        <p>Most questions are a simple click. You don't have to finish in one sitting: answers save automatically, and you can come back with your private link. Nothing is sent to Continuant Healthcare Solutions until you click <b>Submit</b>, and you can still edit after submitting.</p>
        <div class="resume"><b>Your private link</b> (bookmark or copy it to finish later):<br><code id="rl">${esc(S.resume_link)}</code><div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="copy">Copy link</button></div></div>
        <div class="callout privacy"><b>Have these handy:</b> ${esc(handy.join(", "))}.</div>
        <div class="callout"><b>We never ask for passwords.</b> Not for CAQH, PECOS, payer websites, your EHR, clearinghouse or your bank. When we need access, we'll ask you to grant it to Continuant Healthcare Solutions directly.</div>
        <span class="hipaa">🛡️ SSNs, birth dates, TIN and bank numbers are encrypted · private uploads</span>`;
    },
    10() {
      ensureList("locations", 1, () => ({ street1: "", street2: "", city: "", state: "", zip: "", county: "" }));
      syncPrimaryFromNpi();
      const ein = get("situation.ein_registered") === "Y";
      const haveNpi = get("business.npi_status") === "have";
      return `${editBanner()}${eb(10)}<h1>${V2() ? "Identity &amp; group information" : "Identity basics"}</h1>
        ${note(V2() ? "We confirm your practice identity against public data: the national NPI Registry (NPPES) for your group NPI, and ZIP / address data for your clinic. Owners, more locations and documents come later as project tasks." : "Just the basics we need to open your official customer record. You can add owners, additional locations, and documents later.")}
        ${V2() ? verifyPanel() : ""}
        ${sec("Who should we contact?")}
        ${text("contact.name", "Your name", { ac: "name" })}
        <div class="row-2">${text("contact.email", "Email", { type: "email", ac: "email" })}${text("contact.phone", "Phone", { type: "tel", ac: "tel", ph: "(555) 123-4567" })}</div>
        ${sec("Your business")}
        ${note("Payers reject applications when names don't match. Enter the legal name <b>exactly</b> as it appears on your IRS letter (CP575 / 147C).")}
        ${text("business.legal_name", "Legal business name")}
        ${chips("business.dba_yn", "Do you operate under a DBA (doing business as) name?", YN, { small: true })}
        ${get("business.dba_yn") === "Y" ? text("business.dba_name", "DBA name") : ""}
        ${chips("situation.ein_registered", "Is the business already registered with the IRS (do you have an EIN / TIN)?", YN, { small: true })}
        ${ein ? secure("business.tin", "TIN / EIN", "business.tin", { inputmode: "numeric", ph: "12-3456789", max: 12 }) : ""}
        ${chips("business.npi_status", "Does your group already have its own (Type 2) NPI?", [["have", "Yes"], ["need", "No, we need one"]], { small: true })}
        ${haveNpi ? `<div class="row-npi">${text("business.type2_npi", "Group NPI (Type 2)", { inputmode: "numeric", max: 10, hint: "We'll fill in your practice name, address and phone from the national NPI Registry." })}<button class="btn btn-ghost btn-small" type="button" data-npi="business.type2_npi">Look up &amp; fill</button></div><div class="npi-out" id="npi-${fid("business.type2_npi")}"></div>${groupReviewBox()}
          <button class="btn-link" type="button" data-npifind="group">Don't know it? Search the NPI Registry</button><div id="npifind-group"></div>` : ""}
        ${sec("Primary clinic address")}
        ${addressBlock("locations.0", "Primary practice location")}`;
    },
    16() {
      const pay = (S.milestone && S.milestone.payment) || {};
      return `${editBanner()}${eb(16)}<h1>First payment</h1>
        ${note("This invoice is only the setup and initial charges from your signed agreement — not monthly fees or later installments. Monthly maintenance and RCM fees, if any, are invoiced separately.")}
        ${paySection()}
        ${pay.status === "skipped" ? `<div class="callout">You chose to skip payment for now. Your Continuant Healthcare Solutions team will send the invoice later.</div>` : ""}`;
    },
    15() { return baaView(); },
    17() { return projectView(); },
    11() {
      if (V2()) {
        return `${editBanner()}${eb(11)}<h1>Practice details</h1>
        ${note("Your contact, legal name, DBA and group NPI are already on file from step 2. A few more details about the business:")}
        ${chips("business.entity_type", "Entity type", opt("business.entity_type"), { small: true })}
        ${get("business.dba_yn") === "Y" ? uploadBox("dba_proof", "Proof of DBA", "Assumed-name certificate or state filing.") : ""}
        ${text("business.specialty", "Practice specialty", { list: "dl-spec" })}
        <datalist id="dl-spec">${(L.specialties || []).map((s) => `<option value="${esc(s)}">`).join("")}</datalist>`;
      }
      return `${editBanner()}${eb(11)}<h1>Practice identity</h1>
        ${note("We ask for these once and use them for every part of your project.")}
        ${sec("Who should we contact?")}
        ${text("contact.name", "Your name", { ac: "name" })}
        <div class="row-2">${text("contact.email", "Email", { type: "email", ac: "email" })}${text("contact.phone", "Phone", { type: "tel", ac: "tel", ph: "(555) 123-4567" })}</div>
        ${sec("Your business")}
        ${note("Payers reject applications when names don't match. Enter the legal name <b>exactly</b> as it appears on your IRS letter (CP575 / 147C).")}
        ${text("business.legal_name", "Legal business name")}
        ${chips("business.entity_type", "Entity type", opt("business.entity_type"), { small: true })}
        ${chips("business.dba_yn", "Do you operate under a DBA (doing business as) name?", YN, { small: true })}
        ${get("business.dba_yn") === "Y" ? text("business.dba_name", "DBA name") + uploadBox("dba_proof", "Proof of DBA", "Assumed-name certificate or state filing.") : ""}
        ${text("business.specialty", "Practice specialty", { list: "dl-spec" })}
        ${chips("business.npi_status", "Does your group already have its own (Type 2) NPI?", [["have", "Yes"], ["need", "No, we need one"]], { small: true })}
        ${get("business.npi_status") === "have" ? `<div class="row-npi">${text("business.type2_npi", "Group NPI (Type 2)", { inputmode: "numeric", max: 10, hint: "We'll fill in your practice name, address and phone from the national NPI Registry." })}<button class="btn btn-ghost btn-small" type="button" data-npi="business.type2_npi">Look up &amp; fill</button></div><div class="npi-out" id="npi-${fid("business.type2_npi")}"></div>${groupReviewBox()}
          <button class="btn-link" type="button" data-npifind="group">Don't know it? Search the NPI Registry</button><div id="npifind-group"></div>` : ""}
        <datalist id="dl-spec">${(L.specialties || []).map((s) => `<option value="${esc(s)}">`).join("")}</datalist>`;
    },
    12() {
      const n = ownN();
      const list = ensureList("owners.list", n, () => ({ uid: uid() }));
      const cards = list.slice(0, n).map((o, i) => { const p = `owners.list.${i}`;
        return `<div class="addr"><h3>Owner ${i + 1}</h3><div class="row-3">${text(p + ".name", "Full legal name")}${text(p + ".title", "Title", { required: false })}${text(p + ".pct", "% owned", { inputmode: "decimal", max: 6 })}</div></div>`; }).join("");
      const signerOpts = list.slice(0, n).map((o, i) => [String(i), o.name || `Owner ${i + 1}`]).concat([["other", "Someone else"]]);
      const sameBtn = (role, label) => {
        const SAO = window.SameAsOwner;
        const contact = get("contact") || {};
        const named = list.slice(0, n).filter((o) => SAO.hasCopyableFields(SAO.ownerBillingFields(o, contact)));
        const disabled = !named.length;
        const hint = disabled ? `<p class="hint">Add an owner's name above first.</p>` : "";
        const picker = !disabled && n > 1
          ? `<select class="same-owner-src" data-same-owner-src="${role}" aria-label="Owner to copy into ${esc(label)}">${list.slice(0, n).map((o, i) => `<option value="${i}">${esc((o && o.name) || `Owner ${i + 1}`)}</option>`).join("")}</select>`
          : "";
        return `<div class="same-owner">${picker}<button class="btn btn-ghost btn-small" type="button" data-same-owner="${role}"${disabled ? " disabled" : ""}>Same as Owner</button>${hint}</div>`;
      };
      const bc = (role, label) => `<div class="addr"><div class="prov-head same-owner-head"><h3>${label}</h3>${sameBtn(role, label)}</div>
        <div class="row-2">${text(`billing_contacts.${role}.first`, "First name")}${text(`billing_contacts.${role}.last`, "Last name")}</div>
        <div class="row-2">${text(`billing_contacts.${role}.email`, "Email", { type: "email" })}${text(`billing_contacts.${role}.phone`, "Phone", { type: "tel", ph: "(555) 123-4567" })}</div></div>`;
      return `${editBanner()}${eb(12)}<h1>Owners & contacts</h1>
        ${note("List every owner with 5% or more. Ownership should total 100%.")}
        ${chips("owners.count", "How many owners (5% or more)?", opt("owners.count"), { small: true })}
        ${cards}<div class="err" data-err="owners.total_pct"></div>
        ${n ? chips("signer.mode", "Who can sign contracts for the practice (authorized official)?", signerOpts) : ""}
        ${get("signer.mode") === "other" ? `<div class="row-2">${text("signer.name", "Name")}${text("signer.title", "Title")}</div><div class="row-2">${text("signer.email", "Email", { type: "email" })}${text("signer.phone", "Phone", { type: "tel" })}</div>` : ""}
        ${sec("Office manager")}
        ${yn("office_manager.name", "Do you have an office manager?", "Office manager name")}
        ${isNA(get("office_manager.name")) || !get("office_manager.name") ? "" : `<div class="row-2">${text("office_manager.email", "Email", { type: "email" })}${text("office_manager.phone", "Phone", { type: "tel" })}</div>`}
        ${rcmSold() ? sec("Billing contacts") + note("Who should our billing team work with day to day?") + bc("primary", "Primary billing contact") + bc("secondary", "Secondary billing contact") : ""}`;
    },
    13() {
      const cnt = get("practice.location_count") || "", n = locN();
      const locs = ensureList("locations", n, () => ({}));
      syncPrimaryFromNpi();
      const cards = (get("locations") || locs).slice(0, n).map((l, i) => { const p = `locations.${i}`;
        return `<div class="addr"><h3>${i ? `Location ${i + 1}` : "Primary practice location"}</h3>
          <div class="row-3">${zipField(p + ".zip")}${text(p + ".city", "City")}${stateSel(p + ".state")}</div>
          ${text(p + ".street1", "Street address (no PO boxes)")}${text(p + ".street2", "Suite / unit", { required: false })}
          <div class="row-2">${text(p + ".county", "County", { hint: "Filled from the ZIP or the address check." })}${i ? text(p + ".phone", "Location phone", { type: "tel" }) : ""}</div>
          ${verifyBtn(p)}
          ${text(p + ".name", "Location name", { required: false })}
          ${rcmSold() ? text(p + ".group_npi", "Group NPI billed at this location", { inputmode: "numeric", max: 10, hint: "Enter N/A if this location bills under individual NPIs." }) : ""}</div>`; }).join("");
      return `${editBanner()}${eb(13)}<h1>Locations & addresses</h1>
        ${chips("practice.location_count", "How many practice locations?", opt("practice.location_count"), { small: true })}
        ${cards}
        ${cnt === "5+" ? uploadBox("address_file", "List of all locations", "Address, county, phone" + (rcmSold() ? " and group NPI" : "") + " for each. The first four can be entered above.") : ""}
        ${sec("Practice contact details")}
        <div class="row-2">${text("practice.phone", "Practice phone", { type: "tel" })}${text("practice.email", "Practice email", { type: "email" })}</div>
        ${yn("practice.fax", "Do you have a practice fax number?", "Practice fax", { type: "tel" })}
        ${yn("practice.website", "Does the practice have a website?", "Website", { hint: "Payers list it in their directories." })}
        ${sec("Mailing & payment addresses")}
        ${chips("practice.mailing_same", "Is your mailing address the same as the primary location?", YN, { small: true })}
        ${get("practice.mailing_same") === "N" ? addressBlock("practice.mailing", "Mailing address") : ""}
        ${chips("practice.remit_mode", "Where should payers send payments and correspondence (remittance address)?", opt("practice.remit_mode"))}
        ${get("practice.remit_mode") === "other" ? addressBlock("practice.remit", "Remittance address") : ""}`;
    },
    14() {
      const ein = get("situation.ein_registered") === "Y", needTin = ein || rcmSold();
      return `${editBanner()}${eb(14)}<h1>Tax ID & documents</h1>
        ${chips("situation.ein_registered", "Is the business already registered with the IRS (do you have an EIN / TIN)?", YN, { small: true })}
        ${needTin ? `${secure("business.tin", "TIN / EIN", "business.tin", { inputmode: "numeric", ph: "12-3456789", max: 12, hint: ein ? undefined : "For a sole proprietor billing under an SSN, enter that 9-digit number. Stored encrypted." })}
          ${uploadBox("ein_letter", "IRS EIN letter (CP575 or 147C)", `The CP575 is the letter the IRS mailed when your EIN was assigned. Lost it? Call the IRS for a 147C copy (<a href="${esc(L.irs.cp575)}" target="_blank" rel="noopener">irs.gov</a>).`)}`
          : note(`No EIN yet? We'll add a task for you to <a href="${esc(L.irs.ein_apply)}" target="_blank" rel="noopener">apply online at irs.gov</a> and upload the CP575 letter when it arrives.`)}
        ${uploadBox("w9", "Signed and dated W-9", `Use the current IRS form (<a href="${esc(L.irs.w9)}" target="_blank" rel="noopener">download the W-9 from irs.gov</a>). The name and TIN must match your IRS letter, and the address should be your remittance address.`)}`;
    },
    21() {
      return `${editBanner()}${eb(21)}<h1>Consulting goals</h1>
        ${note("Help your consultant prepare for the first working session.")}
        ${chips("consulting.focus", "What's the main focus of the consulting engagement?", RCMO.focus)}
        ${text("consulting.goals", "What does a great outcome look like?", { area: true, max: 3000 })}
        ${text("consulting.challenges", "Biggest challenges right now", { area: true, max: 3000, required: false })}
        <div class="row-2">${text("consulting.timeline", "When would you like to see results?", { ph: "e.g. within 90 days", max: 200 })}${text("consulting.stakeholders", "Who should join the sessions?", { ph: "Names and roles", max: 1000 })}</div>
        ${text("consulting.notes", "Anything else we should know?", { area: true, max: 3000, required: false })}`;
    },
    1() {
      return `${editBanner()}${eb(1)}<h1>Your situation</h1>
        ${note("Quick ones first: just click your answers.")}
        ${chips("situation.medicare", "Do you want to enroll with Medicare?", YN, { small: true })}
        ${chips("situation.medicaid", "Do you want to enroll with Medicaid?", YN, { small: true })}
        ${chips("situation.california", "Is any practice location in California?", YN, { small: true, hint: "California Medi-Cal has extra steps; we'll plan for them." })}
        ${chips("situation.kind", "Which best describes your practice?", opt("situation.kind"))}
        ${get("situation.kind") === "other" ? text("situation.other", "Tell us a bit more", { area: true, max: 1000 }) : ""}`;
    },
    2() {
      return `${editBanner()}${eb(2)}<h1>Credentialing details</h1>
        ${chips("business.license", "Does your city/county/state require a business license?", opt("business.license"), { small: true })}
        ${get("business.license") === "Y" ? `<div class="row-3">${text("business.license_number", "License number")}${stateSel("business.license_state", "State", { required: false })}${date("business.license_exp", "Expires", { required: false })}</div>${uploadBox("business_license", "Business license copy")}` : ""}
        ${date("business.opening_date", "Target Date for Practice to Start:", { hint: "The date you opened or plan to open.", cls: "target-start" })}
        ${yn("business.ehr", "Do you use an EHR / practice management system yet?", "Which EHR / practice management system?", { list: "dl-ehr" })}
        ${yn("business.billing_agency", "Does someone already do your billing (in-house or a billing company)?", "Who does your billing?")}
        <datalist id="dl-ehr">${(L.ehrs || []).map((s) => `<option value="${esc(s)}">`).join("")}</datalist>`;
    },
    3() {
      const n = ownN(), list = ensureList("owners.list", n, () => ({ uid: uid() }));
      const cards = list.slice(0, n).map((o, i) => { const p = `owners.list.${i}`;
        return `<div class="addr"><h3>${esc(o.name || `Owner ${i + 1}`)}</h3>
          <div class="row-2">${secure(`owners.${o.uid}.dob`, "Date of birth", p + ".dob", { type: "date", max: 10, hint: "Encrypted. Only the birth year is shown back." })}${secure(`owners.${o.uid}.ssn`, "SSN", p + ".ssn", { inputmode: "numeric", ph: "123-45-6789", max: 11 })}</div>
          <div class="row-3">${text(p + ".birth_city", "City of birth")}${text(p + ".birth_state", "State of birth", { required: false, hint: "If born in the US." })}${text(p + ".birth_country", "Country of birth")}</div>
          ${secure(`owners.${o.uid}.home_street`, "Home street address", p + ".home_street", { max: 200, ph: "123 Main St" })}
          <div class="row-3">${zipField(p + ".home_zip")}${text(p + ".home_city", "City")}${stateSel(p + ".home_state")}</div></div>`; }).join("");
      return `${editBanner()}${eb(3)}<h1>Owner details</h1>
        ${note("Medicare and Medicaid require these for every owner with 5% or more. Owners' names and percentages are in <b>Owners &amp; contacts</b>.")}
        ${n ? cards : `<p class="muted">Add your owners in Owners &amp; contacts first.</p>`}`;
    },
    4() {
      const n = locN(), locs = ensureList("locations", n, () => ({}));
      const cards = locs.slice(0, n).map((l, i) => { const p = `locations.${i}`;
        return `<div class="addr"><h3>${esc([l.street1, l.city].filter(Boolean).join(", ") || (i ? `Location ${i + 1}` : "Primary practice location"))}</h3>
          <div class="row-3">${text(p + ".landlord", "Landlord / property owner", { required: false })}${date(p + ".lease_start", "Lease start")}${date(p + ".lease_end", "Lease end", { required: false })}</div>
          ${uploadBox("lease", "Lease or other proof of location", "A signed lease, or a utility bill / occupancy letter if you own the space.", String(i))}</div>`; }).join("");
      return `${editBanner()}${eb(4)}<h1>Hours & proof of location</h1>
        ${note("Addresses are in <b>Locations &amp; addresses</b>. Here we just need proof of each location and your hours.")}
        ${n ? cards : `<p class="muted">Add your locations in Locations &amp; addresses first.</p>`}
        ${sec("Office hours")}${hoursTable()}
        ${n > 1 ? chips("practice.hours_same_all", "Same hours at every location?", YN, { small: true }) : ""}
        ${n > 1 && get("practice.hours_same_all") === "N" ? text("practice.hours_notes", "Hours at the other locations", { area: true, max: 1000 }) : ""}
        ${yn("practice.patient_limits", "Do you limit which patients you see (for example ages 18+, or new patients by referral only)?", "Describe the patient limitations")}`;
    },
    6() {
      if (credSold()) return views[6]();
      const rows = get("providers.list") || [];
      const over = String(get("rcm.providers.over_10")) === "true";
      const cards = rows.map((r, i) => { const p = `providers.list.${i}`; if (!r.uid) r.uid = uid();
        return `<div class="addr prov"><div class="prov-head"><h3>Provider ${i + 1}${r.first || r.last ? ": " + esc(`${r.first || ""} ${r.last || ""}`) : ""}</h3><button class="btn-link" type="button" data-delprov="${i}">Remove provider</button></div>
          <div class="row-npi">${text(p + ".npi", "Individual NPI (Type 1)", { inputmode: "numeric", max: 10 })}<button class="btn btn-ghost btn-small" type="button" data-npi="${p}.npi" data-prov="${i}">Look up &amp; fill</button></div><div class="npi-out" id="npi-${fid(p + ".npi")}"></div>${provReviewBox(i)}
          <div class="row-3">${text(p + ".first", "First name")}${text(p + ".last", "Last name")}${text(p + ".medicare_ptan", "Medicare PTAN", { max: 15, hint: "Enter N/A if none." })}</div></div>`; }).join("");
      return `${editBanner()}${eb(6)}<h1>Providers</h1>
        ${note("List each provider we'll bill for: name, individual NPI and Medicare PTAN.")}
        <div class="err" data-err="providers.list.0.first"></div>
        ${over ? "" : cards}
        ${!over && rows.length < 10 ? `<button class="btn btn-ghost" type="button" id="addlite">+ Add a provider</button>` : ""}
        ${chips("rcm.providers.over_10", "More than 10 providers?", [["true", "Yes, I'll upload a roster"], ["false", "No"]], { small: true, required: false })}
        ${over ? uploadBox("provider_roster", "Provider roster (name, NPI, Medicare PTAN)", `Use our <a href="/cred/static/templates/provider_roster_template.xlsx" download>roster template</a>.`) : ""}`;
    },
    31() {
      const cs = credSold();
      return `${editBanner()}${eb(31)}<h1>Billing setup</h1>
        ${cs ? "" : chips("rcm.group.group_type", "Which best describes your group?", RCMO.group_type)}
        ${cs ? "" : chips("rcm.group.pps_credentialing", "Is Continuant Healthcare Solutions doing your credentialing?", YN, { small: true })}
        ${date("rcm.group.go_live_date", "Billing go-live date", { hint: "At least 10 business days from when you submit." })}
        ${chips("rcm.group.treats_medicare", "Do you treat Medicare patients?", YN, { small: true })}
        ${chips("rcm.group.billing_npi_mode", "Do you bill under the group NPI, individual NPIs, or both?", RCMO.npi_mode, { small: true })}
        ${chips("rcm.group.bills_facility_charges", "Do you bill facility charges?", RCMO.YNU, { small: true })}
        ${text("rcm.group.medicare_group_ptan", "Medicare group PTAN", { max: 15, hint: "Enter N/A if the group doesn't have one yet." })}`;
    },
    32() {
      const ch = get("rcm.systems.uses_clearinghouse") === "Y";
      return `${editBanner()}${eb(32)}<h1>Systems access</h1>
        ${credSold() ? "" : text("business.ehr", "Which EHR / practice management system do you use?", { list: "dl-ehr" })}
        ${chips("rcm.systems.pm_emr_access", "Will you give our billing team user access to your EHR / PM system?", YN, { small: true })}
        ${chips("rcm.systems.payer_portal_access", "Will you give us access to your payer portals?", YN, { small: true })}
        ${chips("rcm.systems.uses_clearinghouse", "Do you use a clearinghouse?", YN, { small: true })}
        ${ch ? text("rcm.systems.clearinghouse_name", "Clearinghouse name") + chips("rcm.systems.clearinghouse_access", "Will you give us clearinghouse access?", YN, { small: true }) : ""}
        ${ch && get("rcm.systems.clearinghouse_access") === "Y" ? text("rcm.systems.clearinghouse_login_holder", "Who holds the clearinghouse login?", { hint: "Just the person's name or role. Please don't send passwords." }) : ""}
        <datalist id="dl-ehr">${(L.ehrs || []).map((s) => `<option value="${esc(s)}">`).join("")}</datalist>`;
    },
    33() {
      return `${editBanner()}${eb(33)}<h1>Billing processes</h1>
        ${text("rcm.billing.procedure_summary", "Briefly describe the services and procedures you bill", { area: true, max: 3000 })}
        ${chips("rcm.billing.billing_rules_engine", "Does your system have a billing rules engine?", YN, { small: true })}
        ${chips("rcm.billing.coding_rules_engine", "Does your system have a coding rules engine?", YN, { small: true })}
        ${chips("rcm.billing.claims_timing", "How often are claims submitted?", RCMO.timing, { small: true })}
        ${get("rcm.billing.claims_timing") === "other" ? text("rcm.billing.claims_timing_other", "Describe your claims timing") : ""}
        ${sec("Your top 3 objectives for billing")}
        ${[0, 1, 2].map((i) => text(`rcm.billing.objectives.${i}`, `Objective ${i + 1}`, { max: 300 })).join("")}`;
    },
    34() {
      return `${editBanner()}${eb(34)}<h1>Payers for billing</h1>
        ${enrollmentOnFileBlock("rcm.payers", A.rcm && A.rcm.payers, "rcm")}
        ${chips("rcm.payers.fee_schedules", "Do you have your payer fee schedules?", RCMO.YNU, { small: true })}`;
    },
    8() {
      const errs = S.errors || {}, n = Object.keys(errs).length, byStep = {};
      Object.keys(errs).forEach((k) => { const s = stepOf(k); (byStep[s] = byStep[s] || []).push(errs[k]); });
      const m = S.masks || {}, b = A.business || {}, pr = A.practice || {}, lab = (v) => (L.labels || {})[v] || v || "—";
      const rows = {
        2: [["Target Date for Practice to Start", fmtDate(b.opening_date)]],
        11: [["Contact", `${A.contact?.name || ""} · ${A.contact?.email || ""}`], ["Legal name", b.legal_name], ["Group NPI", b.npi_status === "have" ? b.type2_npi : lab(b.npi_status)], ["NPI Registry", KUI.formatNpiReviewSummary(get("npi_review.group"))]],
        5: [["Bank", `${(A.banking || {}).bank_name || ""} · ${(A.banking || {}).account_name || ""}`], ["Routing / account", `${m["banking.routing"] || "—"} / ${m["banking.account"] || "—"}`]],
        12: (A.owners?.list || []).slice(0, ownN()).map((o, i) => [`Owner ${i + 1}`, `${o.name || ""} · ${o.pct || "?"}% · SSN ${m[`owners.${o.uid}.ssn`] || "—"} · DOB ${m[`owners.${o.uid}.dob`] || "—"}`]),

        13: [["Locations", pr.location_count], ...(A.locations || []).slice(0, locN()).map((l, i) => [`Location ${i + 1}`, `${l.street1 || ""}, ${l.city || ""}, ${l.state || ""} ${l.zip || ""}`])],
        14: [["TIN / EIN", m["business.tin"] || "—"]],
        15: [["Status", baaStatusText()]],
        21: [["Focus", (RCMO.focus.find(([v]) => v === A.consulting?.focus) || [0, "—"])[1]]],
        6: (A.providers?.list || []).map((p, i) => [`Provider ${i + 1}`, `${p.first || ""} ${p.last || ""} · NPI ${p.npi || ""} · SSN ${m[`providers.${p.uid}.ssn`] || "—"} · DOB ${m[`providers.${p.uid}.dob`] || "—"}`]),
        7: Object.values(A.payers?.selected || {}).map((p) => [p.name, lab(p.in_network)]),
        31: [["Go-live", fmtDate(A.rcm?.group?.go_live_date)]],
      };
      let lastPhase = "";
      const block = (s) => { const ph = PH[s]; const head = ph !== lastPhase ? `<h2 class="sec-title">${esc(PHASE_NAME[ph] || "")}</h2>` : ""; lastPhase = ph;
        return `${head}<div class="review-sec"><div class="review-head"><h3>${rank(s)}. ${esc(STEPS[s])}</h3>${byStep[s] ? `<span class="pill bad">${byStep[s].length} to fix</span>` : '<span class="pill ok">Complete</span>'}<button class="btn-link" type="button" data-goto="${s}">Edit</button></div>
        <dl class="kv">${(rows[s] || []).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v || "—")}</dd>`).join("")}</dl>
        ${byStep[s] ? `<div class="err-list"><ul>${byStep[s].slice(0, 8).map((e) => `<li>${esc(e)}</li>`).join("")}${byStep[s].length > 8 ? `<li>…and ${byStep[s].length - 8} more</li>` : ""}</ul></div>` : ""}</div>`; };
      return `${editBanner()}<p class="eyebrow">Almost done</p><h1>Review & ${S.status === "editing" ? "resubmit" : "submit"}</h1>
        ${stillNeededBanner().head}
        ${clarPanel()}
        ${ORDER.map(block).join("")}
        <div class="btn-row"><button class="btn btn-primary" type="button" id="submit" ${stillNeededBanner().disabled ? "disabled" : ""}>${S.status === "editing" ? "Resubmit" : "Submit"}</button></div>
        <p class="mt"><span class="hipaa">🛡️ Sensitive numbers are encrypted · private uploads</span></p>
        ${paySection()}`;
    },
    9() {
      return `<div class="center"><div class="emoji">✅</div><h1>Thank you! Your onboarding form is ${S.edit_count ? "updated" : "submitted"}.</h1>
        <p class="lead">Your Continuant Healthcare Solutions team will verify everything and start ${esc(IM.products_phrase)}. We'll contact you if anything else is needed. We will never ask you to email a password.</p>
        ${followupThanks()}
        <p class="muted">Submitted ${esc(new Date(S.submitted_at || Date.now()).toLocaleString())}</p>
        <div class="btn-row center-row"><button class="btn btn-ghost" type="button" id="edit">Edit my answers</button></div>
        <p class="hint">Need to change something? Click Edit. Your changes are tracked and your team is notified when you resubmit.</p></div>
        ${baaDonePanel()}
        ${paySection()}`;
    },
  };
  const PREFIX = [["contact.", 1], ["situation.", 1], ["business.npi_status", 1], ["business.type2_npi", 1], ["npi_review.group", 1], ["npi_review.providers", 6], ["business.", 2], ["uploads.ein_letter", 2], ["uploads.dba_proof", 2], ["uploads.business_license", 2], ["uploads.w9", 2],
    ["owners.", 3], ["signer.", 3], ["office_manager.", 3], ["practice.", 4], ["locations.", 4], ["uploads.lease", 4], ["uploads.address_file", 4],
    ["coverage.", 5], ["banking.", 5], ["uploads.clia_cert", 5], ["uploads.gl_coi", 5], ["uploads.wc_coi", 5], ["uploads.eft_doc", 5],
    ["providers.", 6], ["uploads.provider_", 6], ["payers.", 7]];
  const stepOf = (p) => (ERRSTEP[p] !== undefined ? ERRSTEP[p] : (PREFIX.find(([x]) => p.startsWith(x)) || [0, 0])[1]);
  function fmtDate(iso) { if (!iso) return "—"; const [y, m, d] = iso.split("-"); return `${m}-${d}-${y}`; }

  async function payerRecs(btn) {
    btn.disabled = true; const label = btn.textContent; btn.textContent = "Analyzing…";
    try {
      await saveNow();
      const cap = (S.recap && S.recap.payer_count) ? +S.recap.payer_count : 10;
      const d = await api("POST", "/payer-recommendations", { n: cap });
      set("payers.mode", "analyze");
      set("payers.recommendation", d.recommendation);
      absorb(d, false);
      render(true);
      toast("Here are your top payers. Check the ones you want.");
    } catch (e) { toast(e.message); btn.disabled = false; btn.textContent = label; }
  }
  async function loadPayers(states) {
    const key = states.join(",");
    if (loadPayers.pending === key) return;
    loadPayers.pending = key;
    try { payerCatalog = await api("GET", `/payers?states=${encodeURIComponent(key)}`); payerStates = key; if (step === 7) render(true); }
    catch (e) { toast(e.message); } finally { loadPayers.pending = null; }
  }

  /* v2 step 3: payers chosen (selected + "other" lines) vs. the number purchased in the signed agreement. */
  function payerCount() {
    const sel = get("payers.selected") || {};
    const other = String(get("payers.other") || "").split(/[\n;,]+/).filter((x) => x.trim() && !/^n\/?a$/i.test(x.trim())).length;
    return Object.keys(sel).length + other;
  }
  const payerCap = () => (V2() && S.recap && S.recap.payer_count ? +S.recap.payer_count : 0);
  function capCheckboxes() {
    const cap = payerCap(); if (!cap) return;
    const full = payerCount() >= cap;
    document.querySelectorAll("input[data-payer]").forEach((el) => { if (!el.checked) { el.disabled = full; el.closest("label, tr")?.classList.toggle("at-cap", full); } });
  }
  function stillNeededBanner() {
    const items = S.still_needed || [];
    const baaBlock = items.some((x) => x.path === "baa.signed");
    const n = items.length;
    if (!n) return { head: `<div class="callout ok">Everything is complete. 🎉</div>`, disabled: false };
    const by = {};
    items.forEach((x) => {
      const s = x.step;
      (by[s] = by[s] || { title: x.step_title || STEPS[s] || `Section ${s}`, items: [] }).items.push(x);
    });
    const list = Object.keys(by).sort((a, b) => rank(+a) - rank(+b)).map((s) => {
      const g = by[s];
      return `<li class="step-label">${esc(`${rank(+s)}. ${g.title}`)}</li>` + g.items.map((i) => `<li><button class="btn-link still-jump" type="button" data-goto="${i.step}" data-focus="${esc(i.path)}">${esc(i.message)}</button></li>`).join("");
    }).join("");
    const note = baaBlock
      ? `<p>Please review and sign the Business Associate Agreement before you submit.</p>`
      : `<p>You can submit now. Your Continuant Healthcare Solutions team will follow up on the items still needed.</p>`;
    return { head: `<div class="still-needed" id="still-needed"><b>${n} item${n > 1 ? "s" : ""} still needed</b>${note}<ul>${list}</ul></div>`, disabled: baaBlock };
  }
  function followupThanks() {
    const n = (S.followups || []).length;
    if (!n) return "";
    return `<p class="lead">We'll follow up on ${n} item${n > 1 ? "s" : ""} that were still needed when you submitted.</p>`;
  }

  // ----------------------------------------------------------------- render / errors / navigation
  function render(keepScroll) {
    const y = window.scrollY;
    applyMustMatchPrefill();
    $("#card").innerHTML = ((IM && IV[step]) || views[step])();
    if (mustMatchPendingSave) { mustMatchPendingSave = false; saveNow(); }
    if (npiLocPendingSave) { npiLocPendingSave = false; dirty = true; saveNow(); }
    if (step === 4 || step === 10 || step === 13) maybeFillPrimaryCounty();
    if (IM && step === 15) baaAfterRender();
    if (step === 7) capCheckboxes();
    $("#step-name").textContent = STEPS[step];
    $("#step-count").textContent = inSec(step) ? stepLabel(step) : (V2() && step === 0 ? stepLabel(0) : "");
    paintProgress();
    $("#nav").classList.toggle("hidden", step === DONE || (!editable() && step === 15));
    $("#back").style.visibility = step === 0 ? "hidden" : "visible";
    $("#next").textContent = step === 0 ? (V2() ? "Confirm & continue" : "Let's start") : step === LAST ? "Review" : (V2() && step === 17 ? "Start project tasks" : "Next");
    $("#next").classList.toggle("hidden", step === REVIEW);
    $("#later").classList.toggle("hidden", step >= REVIEW);
    const skip = $("#skip");
    if (skip) skip.classList.toggle("hidden", !editable() || step === 0 || step === 16 || step === 17 || step === REVIEW || step === DONE);
    const rev = $("#review-jump");
    if (rev) rev.classList.toggle("hidden", !editable() || step === 0 || step === REVIEW || step === DONE);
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
  async function go(to, opts) {
    if (busy) return;
    busy = true;
    try {
      if (!(opts && opts.skip) && !(opts && opts.review) && rank(to) > 0 && step === 0 && S.recap && !["Y", "N"].includes(S.recap.confirmed || "")) {
        toast("Please confirm your purchase, or tell us if something looks wrong.");
        const el = document.getElementById("purchase-agree") || document.getElementById("recap");
        if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
        return;
      }
      dirty = true; await saveNow(opts && opts.skip ? { skip: true } : undefined);
      if (step === 16 && rank(to) > rank(step)) {
        try { const d = await api("POST", "/milestone/acknowledge"); absorb(d, false); } catch { /* gate is best-effort */ }
      }
      if (!(opts && opts.skip) && !(opts && opts.review) && rank(to) > rank(step) && inSec(step)) {
        const bad = Object.keys(S.errors || {}).filter((k) => stepOf(k) === step);
        if (bad.length && !shownErr.has(step)) {
          shownErr.add(step); refreshErrors();
          const el = document.querySelector(`[data-field="${CSS.escape(bad[0])}"]`);
          if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
          toast(`${bad.length} answer${bad.length > 1 ? "s" : ""} on this page still need attention. Click Next again to continue and finish later, or Skip for now.`);
          return;
        }
      }
      if (opts && opts.skip && inSec(step)) shownErr.add(step);
      const d = await api("GET", ""); absorb(d, true);
      step = (to === 0 || to === REVIEW || inSec(to)) ? to : REVIEW;
      if (step === REVIEW) ORDER.forEach((s) => shownErr.add(s));
      render();
      if (go.anchor) { const el = document.getElementById(go.anchor); go.anchor = null; if (el) el.scrollIntoView({ behavior: "smooth", block: "start" }); }
      if (go.focusPath) {
        const p = go.focusPath; go.focusPath = null;
        const el = document.querySelector(`[data-field="${CSS.escape(p)}"], [data-err="${CSS.escape(p)}"], [data-path="${CSS.escape(p)}"], [data-sens="${CSS.escape(p)}"], #${CSS.escape(fid(p))}`);
        if (el) {
          el.scrollIntoView({ behavior: "smooth", block: "center" });
          const inp = el.matches("input,textarea,select,button") ? el : el.querySelector("input,textarea,select,button");
          if (inp && inp.focus) inp.focus();
        }
        shownErr.add(stepOf(p)); refreshErrors();
      }
    } catch (e) { toast(e.message); } finally { busy = false; }
  }
  function toast(msg) { const t = document.createElement("div"); t.className = "toast"; t.textContent = msg; document.body.appendChild(t); setTimeout(() => t.remove(), 3600); }


  async function npiConfirm(key, val) {
    const group = key === "group";
    const i = group ? null : +String(key).replace(/^p/, "");
    const path = group ? "npi_review.group" : `npi_review.providers.${i}`;
    const r = { ...(get(path) || {}) };
    r.correct = val;
    if (val === "N") {
      const ent = { ...(r.entered || {}) };
      if (group) {
        const l0 = (get("locations") || [])[0] || {};
        if (!ent.name) ent.name = get("business.legal_name") || "";
        if (!ent.street1) { ent.street1 = l0.street1 || ""; ent.street2 = l0.street2 || ""; ent.city = l0.city || ""; ent.state = l0.state || ""; ent.zip = l0.zip || ""; }
        if (!ent.phone) ent.phone = get("practice.phone") || "";
      } else {
        const p = get(`providers.list.${i}`) || {};
        if (!ent.first) ent.first = p.first || "";
        if (!ent.last) ent.last = p.last || "";
        if (!ent.name) ent.name = [p.first, p.last].filter(Boolean).join(" ");
      }
      r.entered = ent;
    }
    set(path, r);
    if (val === "Y") {
      const f = r.found || {};
      if (group) {
        const name = KUI.titleOrgName(f.name || "");
        if (name) set("business.legal_name", name);
        if (f.taxonomy_desc) set("business.specialty", f.taxonomy_desc);
        KUI.applyNpiPracticeAddress(LCTX, f, { phonePath: "practice.phone", faxPath: "practice.fax", countPath: "practice.location_count", addressLabel: "practice address", nameIfBlank: name });
      } else {
        const p = `providers.list.${i}`;
        if (f.first) set(p + ".first", f.first.charAt(0) + f.first.slice(1).toLowerCase());
        if (f.last) set(p + ".last", f.last.charAt(0) + f.last.slice(1).toLowerCase());
        if (f.credential && (L.credentials || []).includes(f.credential)) set(p + ".credentials", f.credential);
        if (f.taxonomy_code) set(p + ".taxonomy", f.taxonomy_code);
        if (f.taxonomy_desc) set(p + ".specialty", f.taxonomy_desc);
        const lic = get(p + ".licenses") || [];
        if (f.license_state && f.license_number) set(p + ".licenses", [{ state: f.license_state, number: f.license_number, type: (lic[0] && lic[0].type) || "", exp: (lic[0] && lic[0].exp) || "" }, ...lic.slice(1)]);
      }
    }
    if (val === "N" && group) syncPrimaryFromNpi();
    dirty = true; await saveNow(); render(true);
    toast(val === "Y" ? "Thanks — we filled the form from the NPI Registry." : "Please enter the correct information below.");
    if (group) {
      await maybeFillPrimaryCounty();
      if (val === "Y") await KUI.checkFilledAddress(LCTX, "locations.0");
    }
  }

  async function npiLookup(btn) {
    const path = btn.dataset.npi, npi = (get(path) || "").replace(/\D/g, "");
    const out = document.getElementById("npi-" + fid(path));
    if (npi.length !== 10) return toast("Enter the 10-digit NPI first.");
    btn.disabled = true;
    try {
      const d = await api("GET", `/npi/${npi}`);
      if (d.result !== "found") { if (out) out.textContent = d.result === "not_found" ? "Not found in the NPPES registry. Please double-check the number." : "Registry lookup unavailable right now."; return; }
      if (btn.dataset.prov !== undefined) {
        const i = +btn.dataset.prov, p = `providers.list.${i}`;
        if (d.enumeration_type !== "NPI-1") { if (out) out.textContent = "That's an organization (Type 2) NPI. Enter the provider's individual NPI."; return; }
        const list = get("npi_review.providers") || []; list[i] = { npi, found: KUI.snapshotNpiFound(d), correct: "", note: "", entered: {} };
        set("npi_review.providers", list); dirty = true; await saveNow(); render(true);
        toast(`Found ${d.name}. Please confirm whether this information is correct.`);
      } else {
        if (d.enumeration_type !== "NPI-2") { if (out) out.textContent = `NPPES: ${d.name} is an individual NPI. Please enter the group (organization, Type 2) NPI.`; return; }
        set("npi_review.group", { npi, found: KUI.snapshotNpiFound(d), correct: "", note: "", entered: {} });
        dirty = true; await saveNow(); render(true);
        toast(`Found ${d.name}. Please confirm whether this information is correct.`);
      }
    } catch (e) { toast(e.message); } finally { btn.disabled = false; }
  }

  /* ------------------------------------------------------------ HIPAA Business Associate Agreement (section 15)
     The full text is fetched only when this section opens. Signing posts the SHA-256 the server computed for the exact text shown. */
  let BAA = null, BAAF = {}, baaLoading = false;
  const baaLink = (inline) => `/cred/api/f/${encodeURIComponent(token)}/baa.pdf${inline ? "?inline=1" : ""}`;
  function baaStatusText() {
    const b = S.baa; if (!b) return "—";
    const r = b.record;
    if (b.status === "countersigned") return `Fully executed · signed by ${r.signer_name} on ${r.agreement_date}`;
    if (b.status === "signed") return `Signed by ${r.signer_name} on ${r.agreement_date} · awaiting Continuant countersignature`;
    return b.required ? "Not signed yet (required before submitting)" : "Not signed yet";
  }
  async function loadBaa(force) {
    if (baaLoading || (BAA && !force)) return;
    baaLoading = true;
    try { BAA = await api("GET", "/baa"); } catch (e) { toast(e.message); } finally { baaLoading = false; }
    if (step === 15) render(true);
  }
  function baaDoc() {
    /* The IN WITNESS WHEREOF signature block is omitted here (it still appears, filled, in the PDF). */
    const blocks = BAA.blocks.filter((b) => !/^\s*IN WITNESS WHEREOF\b/i.test(b.t || "")).map((b) => {
      if (b.k === "title") return `<h2 class="baa-title">${esc(b.t)}</h2>`;
      if (b.k === "h") return `<h3 class="baa-h">${esc(b.t)}</h3>`;
      const lab = /^(\(?[0-9A-Za-z]{1,5}[.)]|[0-9]{1,2}|[ivx]{1,4})\s+/.test(b.t);
      return `<p class="baa-p baa-l${Math.min(b.lvl, 6)}${lab ? " baa-hang" : ""}">${esc(b.t)}</p>`;
    }).join("");
    return `<div class="baa-doc" tabindex="0" aria-label="Business Associate Agreement text">${blocks}</div>`;
  }
  function baaView() {
    if (!BAA) { loadBaa(); return `${eb(15)}<h1>Business Associate Agreement</h1><p class="muted">Loading the agreement…</p>`; }
    if (!BAA.enabled) return `${eb(15)}<h1>Business Associate Agreement</h1><p class="muted">No agreement is needed right now.</p>`;
    const r = BAA.record, signed = !!r;
    const tools = `<div class="btn-row baa-tools"><a class="btn btn-ghost btn-small" href="${baaLink(true)}" target="_blank" rel="noopener">Print / open PDF</a><a class="btn btn-ghost btn-small" href="${baaLink(false)}" download>${signed ? "Download your signed copy (PDF)" : "Download PDF"}</a></div>`;
    const back = S.status && !editable() ? `<div class="btn-row"><button class="btn btn-ghost" type="button" id="baa-back">Back</button></div>` : "";
    const head = `${editBanner()}${eb(15)}<h1>Business Associate Agreement</h1>`;
    if (signed) {
      const cs = r.countersigned ? `Countersigned by ${esc(r.cs_name)} (${esc(r.cs_title)}) for Continuant Healthcare Solutions. This agreement is fully executed.` : "Continuant Healthcare Solutions will countersign, and the fully executed copy will then be available here.";
      return `${head}<div class="callout ok baa-status"><b>✓ Signed</b> by ${esc(r.signer_name)}, ${esc(r.signer_title)} on ${esc(r.agreement_date)}.<br>${cs}</div>
        ${tools}${baaDoc()}<p class="hint">Document fingerprint (SHA-256): <code class="baa-hash">${esc(r.doc_sha256)}</code></p>${back}`;
    }
    const intro = `<p class="lead">HIPAA requires a Business Associate Agreement before we handle your patients' protected health information for any part of your project. It's filled in from Section 1. Please read it, then sign below.</p>`;
    if (!BAA.ready) return `${head}${intro}<div class="err-list"><b>We need a couple of details from Section 1 to fill in the agreement:</b><ul>${BAA.missing.map((m) => `<li>${esc(m)}</li>`).join("")}</ul>
      <div class="btn-row"><button class="btn btn-ghost btn-small" type="button" data-goto="11">Go to Practice identity</button><button class="btn btn-ghost btn-small" type="button" data-goto="13">Go to Locations</button></div></div>${tools}${baaDoc()}${back}`;
    const pf = BAA.prefill || {};
    ["signer_name", "signer_email", "signer_phone"].forEach((k) => { if (BAAF[k] === undefined) BAAF[k] = pf[k] || ""; });
    const f = (k, label, type, ac) => `<div class="field"><label for="baa-${k}">${label} <span class="req" aria-hidden="true">*</span></label><input id="baa-${k}" data-baa="${k}" type="${type || "text"}" ${ac ? `autocomplete="${ac}"` : ""} value="${esc(BAAF[k] || "")}"><div class="err" data-baaerr="baa.${k}"></div></div>`;
    const req = BAA.required ? "Signing is required before you submit your onboarding form." : "Signing is optional for now.";
    return `${head}${intro}
      <div class="callout"><b>Covered Entity:</b> ${esc(BAA.ce_name)}, ${esc(BAA.ce_address)}<br><b>Agreement date:</b> the day you sign (${esc(BAA.agreement_date)}) <span class="muted">· ${req}</span></div>
      ${tools}${baaDoc()}
      <h2 class="sec-title">Sign the agreement</h2>
      <div class="row-2">${f("signer_name", "Your full name", "text", "name")}${f("signer_title", "Your title", "text", "organization-title")}</div>
      <div class="row-2">${f("signer_email", "Email", "email", "email")}${f("signer_phone", "Phone", "tel", "tel")}</div>
      ${f("typed_signature", "Type your full name to sign", "text", "off")}
      <div class="field"><label>Draw your signature <span class="muted">(optional)</span></label><canvas id="baa-pad" class="baa-pad" width="640" height="170" aria-label="Signature pad"></canvas>
        <div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="baa-clear">Clear drawing</button></div><div class="err" data-baaerr="baa.drawn_signature"></div></div>
      <label class="baa-agree"><input type="checkbox" id="baa-agree" data-baa="agree" ${BAAF.agree ? "checked" : ""}> <span>I have read and agree to this Business Associate Agreement, and I am authorized to sign it on behalf of the Covered Entity (${esc(BAA.ce_name)}).</span></label>
      <div class="err" data-baaerr="baa.agree"></div>
      <div class="baa-signerr" data-err="baa.signed"></div><div class="btn-row"><button class="btn btn-primary" type="button" id="baa-sign">Sign agreement</button></div>
      <p class="hint">With your signature we record your name, the time, your IP address and browser, and a fingerprint of the exact text above. You'll be able to download a signed PDF copy right here.</p>${back}`;
  }
  function baaAfterRender() {
    const c = $("#baa-pad"); if (!c) return;
    const g = c.getContext("2d"); g.lineWidth = 2.4; g.lineCap = "round"; g.lineJoin = "round"; g.strokeStyle = "#0f172a";
    if (BAAF.drawn) { const im = new Image(); im.onload = () => g.drawImage(im, 0, 0); im.src = BAAF.drawn; }
    let down = false, inked = !!BAAF.drawn;
    const pt = (e) => { const r = c.getBoundingClientRect(); return [(e.clientX - r.left) * c.width / r.width, (e.clientY - r.top) * c.height / r.height]; };
    c.addEventListener("pointerdown", (e) => { down = true; c.setPointerCapture(e.pointerId); const [x, y] = pt(e); g.beginPath(); g.moveTo(x, y); e.preventDefault(); });
    c.addEventListener("pointermove", (e) => { if (!down) return; const [x, y] = pt(e); g.lineTo(x, y); g.stroke(); inked = true; e.preventDefault(); });
    const end = () => { if (!down) return; down = false; if (inked) BAAF.drawn = c.toDataURL("image/png"); };
    c.addEventListener("pointerup", end); c.addEventListener("pointercancel", end); c.addEventListener("pointerleave", end);
  }
  async function baaSign(btn) {
    document.querySelectorAll("[data-baaerr]").forEach((el) => { el.textContent = ""; });
    btn.disabled = true;
    try {
      const body = { signer_name: BAAF.signer_name || "", signer_title: BAAF.signer_title || "", signer_email: BAAF.signer_email || "",
        signer_phone: BAAF.signer_phone || "", typed_signature: BAAF.typed_signature || "", agree: BAAF.agree === true,
        drawn_signature: BAAF.drawn || null, doc_sha256: BAA.doc_sha256 };
      const d = await api("POST", "/baa/sign", body);
      absorb(d, false); BAAF = {}; await loadBaa(true); toast("Signed and fully executed. Your copy is ready to download.");
    } catch (e) {
      if (e.status === 422 && e.data && e.data.errors) {
        Object.entries(e.data.errors).forEach(([k, m]) => { const el = document.querySelector(`[data-baaerr="${k}"]`); if (el) el.textContent = m; });
        const first = [...document.querySelectorAll("[data-baaerr]")].find((el) => el.textContent); if (first) first.scrollIntoView({ behavior: "smooth", block: "center" });
        toast(e.message);
      } else if (e.status === 409) { toast(e.message); await loadBaa(true); }
      else toast(e.message);
    } finally { btn.disabled = false; }
  }
  function baaDonePanel() {
    const b = S.baa; if (!b) return "";
    if (b.status === "not_started") return `<div class="callout"><b>Business Associate Agreement:</b> not signed yet. <button class="btn btn-ghost btn-small" type="button" id="baa-open">Review &amp; sign</button></div>`;
    return `<div class="callout ok"><b>Business Associate Agreement:</b> ${esc(baaStatusText())}. <a href="${baaLink(false)}" download>Download your copy (PDF)</a> · <button class="btn-link" type="button" id="baa-open">View</button></div>`;
  }
  document.addEventListener("input", (ev) => {
    const el = ev.target;
    if (el.dataset.path) { set(el.dataset.path, el.value); if (el.dataset.npiMirror) set(el.dataset.npiMirror, el.value); queueSave(); if (/\.(home_)?zip$/.test(el.dataset.path)) zipAutofill(el.dataset.path, el.value); }
    else if (el.dataset.recapnote) { recapNote = el.value; clearTimeout(recapTimer); recapTimer = setTimeout(() => saveRecap("N", recapNote), 900); }
    else if (el.dataset.sens) { if (el.value.trim()) SENS[el.dataset.sens] = el.value; else delete SENS[el.dataset.sens]; queueSave(); }
    else if (el.id === "psearch") searchPayers(el.value);
    else if (el.dataset.clar) { CLAR[el.dataset.clar] = el.value; clearTimeout(clarTimer); clarTimer = setTimeout(() => saveClar(false), 900); }
    else if (el.dataset.baa) { BAAF[el.dataset.baa] = el.type === "checkbox" ? el.checked : el.value; }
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
    if (ev.target && ev.target.id === "purchase-agree") {
      purchaseAgree = !!ev.target.checked;
      const btn = document.getElementById("purchase-confirm");
      if (btn) btn.disabled = !purchaseAgree;
      return;
    }
    const el = ev.target;
    if (el.dataset.path && el.tagName === "SELECT") { set(el.dataset.path, el.value); if (el.dataset.npiMirror) set(el.dataset.npiMirror, el.value); queueSave(); return; }
    if (el.dataset.baa && el.type === "checkbox") { BAAF[el.dataset.baa] = el.checked; return; }
    if (el.id === "roster") { set("providers.roster", el.checked); dirty = true; await saveNow(); render(true); return; }
    if (el.dataset.closed) {
      const d = el.dataset.closed; set(`practice.hours.${d}.closed`, el.checked);
      if (el.checked) { set(`practice.hours.${d}.open`, ""); set(`practice.hours.${d}.close`, ""); }
      dirty = true; await saveNow(); render(true); return;
    }
    if (el.dataset.payer) {
      const sel = get("payers.selected") || {};
      if (el.checked && payerCap() && payerCount() >= payerCap()) {
        el.checked = false;
        toast(`Your agreement includes ${payerCap()} payers. Remove one first, or contact your Account Executive to add more.`);
        return;
      }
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
    if (t.dataset.copyWeekdays) {
      const hours = get("practice.hours") || {};
      const result = window.CopyWeekdays.copyWeekdays(hours, t.dataset.copyWeekdays);
      if (!result.ok) { toast("Enter this day's hours first, or mark it closed."); return; }
      hoursUndo = { prev: result.prev };
      set("practice.hours", result.hours);
      dirty = true; await saveNow(); render(true); return;
    }
    if (t.dataset.undoWeekdays) {
      if (hoursUndo && hoursUndo.prev) {
        set("practice.hours", window.CopyWeekdays.applyUndo(get("practice.hours") || {}, hoursUndo.prev));
        hoursUndo = null;
        dirty = true; await saveNow(); render(true);
      }
      return;
    }
    if (t.dataset.sameOwner) {
      if (t.disabled) return;
      const role = t.dataset.sameOwner;
      const sel = document.querySelector(`[data-same-owner-src="${CSS.escape(role)}"]`);
      const list = (get("owners.list") || []).slice(0, ownN());
      const owner = list[sel ? +sel.value : 0] || list[0];
      if (!owner) return;
      const fields = window.SameAsOwner.ownerBillingFields(owner, get("contact") || {});
      ["first", "last", "email", "phone"].forEach((k) => { if (fields[k]) set(`billing_contacts.${role}.${k}`, fields[k]); });
      dirty = true; await saveNow(); render(true); return;
    }
    if (t.dataset.choice) { set(t.dataset.choice, t.dataset.val); dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.yn) {
      const p = t.dataset.yn, cur = get(p) || "";
      if (t.dataset.val === "N") { delete YNS[p]; set(p, "N/A"); }
      else { YNS[p] = "Y"; if (isNA(cur)) set(p, ""); }
      dirty = true; await saveNow(); render(true);
      if (t.dataset.val === "Y") { const el = document.getElementById(fid(p)); if (el) el.focus(); }
      return;
    }
    if (t.dataset.discno) {
      const r = get(`providers.list.${t.dataset.discno}`); if (!r) return;
      r.disclosures = r.disclosures || {}; (L.disclosures || []).forEach((q) => { if (!r.disclosures[q.key]) r.disclosures[q.key] = "N"; });
      dirty = true; await saveNow(); render(true); return;
    }
    if (t.dataset.roster) { set("providers.roster", t.dataset.roster === "Y"); dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.record) { await toggleRecord(t.dataset.record); return; }
    if (t.dataset.location) { await toggleLocation(t.dataset.location); return; }
    if (t.dataset.recap) { await saveRecap(t.dataset.recap, t.dataset.recap === "N" ? (recapNote ?? S.recap?.correction ?? "") : ""); render(true); return; }
    if (t.dataset.pay || t.dataset.payfull || t.dataset.invoice) return startPay(t);
    if (t.dataset.gopay) { go.anchor = "pay"; return go(IM ? 16 : REVIEW); }
    if (t.dataset.verify) return verifyAddress(t);
    if (t.dataset.useaddr) return useAddress();
    if (t.dataset.npifind) return npiFind(t);
    if (t.dataset.npigo) return npiGo(t);
    if (t.dataset.npipick) return npiPick(t);
    if (t.dataset.payerrecs) return payerRecs(t);
    if (t.dataset.payerrecsAll) {
      const rec = get("payers.recommendation") || {}, sel = get("payers.selected") || {};
      (rec.results || []).forEach((r) => { if (payerCap() && Object.keys(sel).length >= payerCap()) return; if (!sel[r.key]) sel[r.key] = { name: r.name, group: "Recommended · " + r.type, states: [rec.inputs.state].filter(Boolean), stedi_payer_id: r.stedi_payer_id || "", in_network: "" }; });
      set("payers.selected", sel); dirty = true; await saveNow(); render(true); return;
    }
    if (t.dataset.innet) { const sel = get("payers.selected") || {}; if (sel[t.dataset.innet]) sel[t.dataset.innet].in_network = t.dataset.val; dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.unpayer) { const sel = get("payers.selected") || {}; delete sel[t.dataset.unpayer]; dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.editEnroll) { enrollEdit[t.dataset.editEnroll] = true; render(true); return; }
    if (t.dataset.goto) { if (t.dataset.focus) go.focusPath = t.dataset.focus; return go(+t.dataset.goto); }

    if (t.dataset.npicorrect) return npiConfirm(t.dataset.npicorrect, t.dataset.val);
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
    if (t.id === "baa-sign") return baaSign(t);
    if (t.id === "baa-clear") { BAAF.drawn = null; const c = $("#baa-pad"); if (c) c.getContext("2d").clearRect(0, 0, c.width, c.height); return; }
    if (t.id === "baa-open") { step = 15; render(); return; }
    if (t.id === "baa-back") { step = DONE; render(); return; }
    switch (t.id) {
      case "purchase-confirm": {
        if (!purchaseAgree) { toast("Please check the box to confirm your purchase."); return; }
        if (!(await saveRecap("Y", recapNote ?? S.recap?.correction ?? ""))) return;
        toast("Purchase confirmed."); return go(nextOf(0));
      }
      case "purchase-flag": {
        if (await saveRecap("N", recapNote ?? S.recap?.correction ?? "")) { toast("Thanks — we'll take a look. You can keep going."); render(true); }
        return;
      }
      case "skip-payment": {
        t.disabled = true;
        try {
          const d = await api("POST", "/invoice/skip");
          absorb(d, false);
          toast("You skipped payment for now. We'll send the invoice later.");
          return go(nextOf(step));
        } catch (e) { toast(e.message); t.disabled = false; }
        return;
      }
      case "saveclar": return saveClar(true);
      case "next": return go(nextOf(step));
      case "skip": return go(nextOf(step), { skip: true });
      case "review-jump": return go(REVIEW, { review: true });

      case "back": return go(prevOf(step));
      case "gopay": go.anchor = "pay"; return go(IM ? 16 : REVIEW);
      case "addlite": { const rows = get("providers.list") || []; if (rows.length < 10) rows.push({ uid: uid() }); set("providers.list", rows); dirty = true; await saveNow(); render(true); return; }
      case "addprov": { const rows = get("providers.list") || []; if (rows.length < (L.max_providers || 15)) rows.push({ uid: uid(), licenses: [{}] }); set("providers.list", rows); dirty = true; await saveNow(); render(true); return; }
      case "copy": try { await navigator.clipboard.writeText(S.resume_link); toast("Link copied"); } catch { toast("Copy the link shown above"); } return;
      case "later": {
        dirty = true; await saveNow();
        $("#card").insertAdjacentHTML("afterbegin", `<div class="resume" id="later-box"><b>Saved.</b> Come back any time with your private link:<br><code>${esc(S.resume_link)}</code><div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="copy">Copy link</button></div></div>`);
        window.scrollTo(0, 0); return;
      }
      case "edit": {
        t.disabled = true;
        try { const d = await api("POST", "/edit", {}); absorb(d, true); step = ORDER[0]; setSave("saved", "Editing: changes save automatically"); render(); }
        catch (e) { toast(e.message); t.disabled = false; }
        return;
      }
      case "submit": {
        t.disabled = true;
        try { dirty = true; await saveNow(); const d = await api("POST", "/submit", {}); absorb(d, true); step = DONE; setSave("saved", "Submitted"); render(); }
        catch (e) {
          if (e.status === 422 && e.data) { S.errors = e.data.errors; S.errors_by_step = e.data.errors_by_step || S.errors_by_step; absorb(S, false); ORDER.forEach((s) => shownErr.add(s)); render(true); toast(e.message); }
          else { toast(e.message); t.disabled = false; }
        }
      }
    }
  });
  document.addEventListener("visibilitychange", async () => {
    if (document.hidden) { saveNow(); saveClar(false); return; }
    if ((step === REVIEW || step === DONE || step === 16) && S.payments) { try { const d = await api("GET", ""); S.payments = d.payments; if (d.milestone) S.milestone = d.milestone; if (!dirty) render(true); } catch { /* ignore */ } }
  });

  (async () => {
    try {
      [L, S] = await Promise.all([fetch("/cred/api/lists").then((r) => r.json()), api("GET", "")]);
      A = S.answers;
      absorb(S, true);
      const cs = S.current_step || 0;
      step = editable() ? ((cs === 0 || cs === REVIEW || inSec(cs)) ? cs : 0) : DONE;
      setSave("saved", editable() ? (S.status === "editing" ? "Editing: changes save automatically" : "Your answers save automatically") : "Submitted");
      render();
    } catch (e) { fatal(e.message); }
  })();
})();
