/* RCM Onboarding wizard. Server is the source of truth for validation (errors come back on every save).
   Sections are shown easiest-first (ORDER). Section ids are what the server stores in current_step and never change
   meaning; answers are stored by field key, so moving a question between sections loses nothing.
   Shared components (progress bar, Qwilr recap, payments, ZIP / address lookups) come from /suite-static/kickoff-ui.js. */
(() => {
  "use strict";
  const KUI = window.KickoffUI;
  const token = decodeURIComponent(location.pathname.split("/").pop());
  const $ = (s, r = document) => r.querySelector(s);
  const esc = KUI.esc;
  const STEPS = { 0: "Welcome", 1: "About your group", 2: "Providers", 3: "Insurance payers", 4: "Systems access", 5: "Billing processes",
    6: "Review & submit", 7: "Submitted", 8: "Locations, tax ID & documents" };
  const ORDER = [1, 4, 3, 5, 2, 8];
  const REVIEW = 6, DONE = 7, LAST = ORDER[ORDER.length - 1];
  const isSec = (s) => ORDER.includes(s);
  const rank = (s) => (isSec(s) ? ORDER.indexOf(s) + 1 : 0);
  const nextOf = (s) => (s === 0 ? ORDER[0] : isSec(s) ? (ORDER[ORDER.indexOf(s) + 1] ?? REVIEW) : REVIEW);
  const prevOf = (s) => (s === REVIEW ? LAST : isSec(s) ? (ORDER[ORDER.indexOf(s) - 1] ?? 0) : 0);
  const eb = (s) => `<p class="eyebrow">Section ${rank(s)} of ${ORDER.length}</p>`;
  let A = {}, S = {}, L = {}, step = 0, dirty = false, saveTimer = null, pendingTin = null, shownErr = new Set(), busy = false;
  const YNS = {};              // "Yes" clicked on a yes/no question whose details are still blank {path: "Y"}
  let recapNote = null, recapTimer = null;

  const parts = (p) => p.split(".");
  const get = (p) => parts(p).reduce((o, k) => (o == null ? undefined : o[k]), A);
  function set(p, v) {
    const ks = parts(p); let o = A;
    ks.slice(0, -1).forEach((k, i) => { if (o[k] == null || typeof o[k] !== "object") o[k] = /^\d+$/.test(ks[i + 1]) ? [] : {}; o = o[k]; });
    o[ks[ks.length - 1]] = v;
  }

  async function api(method, path, body, isForm) {
    const r = await fetch(`/rcm/api/f/${encodeURIComponent(token)}${path}`, {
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
    if (!dirty || S.status !== "draft") return;
    dirty = false;
    const body = { answers: A, step: step === DONE ? undefined : step };
    if (pendingTin !== null) body.tin = pendingTin;
    try {
      const d = await api("PUT", "/answers", body);
      if (pendingTin !== null && !d.errors["group.tin"]) pendingTin = null;
      absorb(d, false);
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
  const paintProgress = () => KUI.paintProgress({ S, order: ORDER, steps: STEPS, step, done100: S.status && S.status !== "draft" });
  function fatal(msg) { $("#nav").classList.add("hidden"); $("#card").innerHTML = `<div class="emoji">🔒</div><h1>${esc(msg)}</h1>`; }

  // ----------------------------------------------------------------- field builders
  const errOf = (p) => (S.errors || {})[p];
  const R = '<span class="req">*</span>';
  function wrap(path, label, inner, hint, required = true) {
    return `<div class="field" data-field="${esc(path)}"><label for="${fid(path)}">${label}${required ? R : ""}</label>${inner}${hint ? `<div class="hint">${hint}</div>` : ""}<div class="err" data-err="${esc(path)}"></div></div>`;
  }
  const fid = (p) => "f-" + p.replace(/[^a-z0-9]/gi, "-");
  function text(path, label, o = {}) {
    const v = get(path) ?? "";
    const attrs = `id="${fid(path)}" data-path="${esc(path)}" type="${o.type || "text"}" ${o.list ? `list="${o.list}"` : ""} ${o.ph ? `placeholder="${esc(o.ph)}"` : ""} ${o.min ? `min="${o.min}"` : ""} ${o.ac ? `autocomplete="${o.ac}"` : 'autocomplete="off"'} ${o.inputmode ? `inputmode="${o.inputmode}"` : ""} maxlength="${o.max || 200}"`;
    const inner = o.area ? `<textarea ${attrs}>${esc(v)}</textarea>` : `<input ${attrs} value="${esc(v)}">`;
    return wrap(path, label, inner, o.hint, o.required !== false);
  }
  function chips(path, label, opts, o = {}) {
    const v = get(path) ?? "";
    const inner = `<div class="chips ${o.small ? "small" : ""} ${o.yn ? "yn" : ""}" role="radiogroup" id="${fid(path)}">` + opts.map(([val, lab]) =>
      `<button type="button" class="chip" role="radio" data-choice="${esc(path)}" data-val="${esc(val)}" aria-pressed="${v === val}">${esc(lab)}</button>`).join("") + "</div>";
    return wrap(path, label, inner, o.hint, o.required !== false);
  }
  const YN = [["Y", "Yes"], ["N", "No"]], YNU = [["Y", "Yes"], ["N", "No"], ["U", "Not sure"]];
  const isNA = (v) => /^\s*(n\/?a|not applicable|does not apply|none)\s*$/i.test(v || "");
  /* Yes/No click box in front of a details field. "No" stores N/A (what the form always accepted); "Yes" reveals the input.
     Existing typed answers show as "Yes" with the text kept. */
  function yn(path, question, detailLabel, o = {}) {
    const v = get(path) ?? "";
    const state = isNA(v) ? "N" : (String(v).trim() ? "Y" : (YNS[path] || ""));
    const inner = `<div class="chips small yn" role="radiogroup" id="${fid(path)}-yn">${YN.map(([val, lab]) =>
      `<button type="button" class="chip" role="radio" data-yn="${esc(path)}" data-val="${val}" aria-pressed="${state === val}">${lab}</button>`).join("")}</div>`;
    const field = wrap(path, question, inner, state === "N" && o.noHint ? o.noHint : (state ? "" : o.hint), true);
    return field + (state === "Y" ? text(path, detailLabel, { ...o, hint: o.detailHint }) : "");
  }
  function stateSel(path) {
    const v = get(path) || "";
    return wrap(path, "State", `<select id="${fid(path)}" data-path="${esc(path)}"><option value="">Choose…</option>${(L.states || []).map((s) => `<option ${s === v ? "selected" : ""}>${s}</option>`).join("")}</select>`);
  }
  function uploadBox(kind, label, hint, required = true) {
    const u = (S.uploads || []).find((x) => x.kind === kind);
    const path = "uploads." + kind;
    const inner = u
      ? `<div class="upload done"><span>📎</span><span class="fname">${esc(u.name)}</span><span class="muted">${(u.size / 1024).toFixed(0)} KB</span><span class="spacer"></span><button class="btn btn-ghost btn-small" type="button" data-unupload="${u.id}">Remove</button></div>`
      : `<div class="upload"><span>⬆️</span><input type="file" id="${fid(path)}" data-upload="${kind}" accept="${(L.allowed_ext || []).join(",")}"><span class="muted">PDF, image, Word, Excel or CSV · up to ${L.max_upload_mb || 10} MB</span></div>`;
    return wrap(path, label, inner, hint, required);
  }
  const verifyBtn = (prefix) => `<div class="btn-row tight"><button class="btn btn-ghost btn-small" type="button" data-verify="${esc(prefix)}">✓ Check address${S.lookups && S.lookups.usps ? " with USPS" : ""}</button></div><div class="verify-out" id="verify-${fid(prefix)}"></div>`;
  /* Location NPI: "Same as the practice NPI?" Yes copies the Type 2 NPI; No asks for this location's NPI (or N/A). */
  function locNpi(i) {
    const path = `locations.${i}.group_npi`, v = get(path) || "", g = get("group.type2_npi") || "";
    const same = g && v === g ? "Y" : v ? "N" : (YNS[path] || "");
    const q = i === 0 ? "Does the primary facility bill under the practice's Type 2 NPI" : `Does address ${i + 1} bill under the practice's Type 2 NPI`;
    const inner = `<div class="chips small yn" role="radiogroup">${YN.map(([val, lab]) => `<button type="button" class="chip" role="radio" data-locnpi="${i}" data-val="${val}" aria-pressed="${same === val}">${lab}</button>`).join("")}</div>`;
    return wrap(path, `${q}${g ? ` (${esc(g)})` : ""}?`, inner, g ? "" : "Enter the practice Type 2 NPI in section 1 first, or choose No.") +
      (same === "N" ? text(path, i === 0 ? "Primary facility group NPI" : `Address ${i + 1} group NPI`, { inputmode: "numeric", max: 12, ph: "10 digits or N/A" }) : "");
  }
  function address(i) {
    const p = `locations.${i}`;
    const title = i === 0 ? "Primary facility address" : `Address ${i + 1}`;
    return `<div class="addr"><h3>${title}</h3>
      <div class="row-3 zip-first">${text(p + ".zip", "ZIP", { inputmode: "numeric", max: 10, hint: "City, state and county fill in from the ZIP." })}${text(p + ".city", "City")}${stateSel(p + ".state")}</div>
      ${text(p + ".street1", "Street address", { ac: "address-line1" })}
      <div class="row">${text(p + ".street2", "Suite / unit", { required: false, ac: "address-line2" })}${text(p + ".county", "County", { required: false, max: 60, hint: "Filled from the ZIP or address check." })}</div>
      ${verifyBtn(p)}${locNpi(i)}</div>`;
  }

  // ----------------------------------------------------------------- steps
  const views = {
    0() {
      const who = S.invited_contact_name ? `, ${esc(S.invited_contact_name.split(" ")[0])}` : "";
      return `<div class="emoji">👋</div><p class="eyebrow">RCM Onboarding</p><h1>Welcome${who}!</h1>
        <p class="lead">This form is designed to start gathering the information needed to complete your project.</p>
        ${KUI.recapPanel(S, { note: recapNote, providerLabel: "Providers" })}
        ${KUI.matchedRecordsPanel(S)}
        <p>You do not have to finish in one sitting. Your answers save automatically, and you can come back any time with your private link below. Nothing is sent to Continuant Healthcare Solutions until you click <b>Submit</b>.</p>
        <div class="resume"><b>Your private link</b> (bookmark or copy it to finish later):<br><code id="rl">${esc(S.resume_link)}</code><div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="copy">Copy link</button></div></div>
        <div class="callout privacy">${ORDER.length} short sections: ${ORDER.map((s) => STEPS[s]).join(", ")}. Have your TIN, NPIs, Medicare PTANs, W-9 and IRS EIN letter handy for the last one. Don't enter any patient information.</div>
        <span class="hipaa">🛡️ HIPAA-conscious · encrypted TIN · private uploads</span>`;
    },
    1() {
      return `${eb(1)}<h1>About your group</h1>
        <p class="lead">Quick clicks first.</p>
        ${chips("group.group_type", "Is this a brand new or established group?", [["brand_new", "Brand new group"], ["established_cred_billing", "Established, CHS credentialing + billing"], ["established_billing_only", "Established, CHS billing only"]])}
        ${chips("group.pps_credentialing", "Is Continuant Healthcare Solutions handling your credentialing too?", YN, { small: true, yn: true })}
        ${chips("group.treats_medicare", "Will you treat Medicare patients?", YN, { small: true, yn: true })}
        ${chips("group.bills_facility_charges", "Do you bill facility charges?", YNU, { small: true })}
        ${chips("group.billing_npi_mode", "Do you bill charges under the group NPI, individual NPIs, or both?", [["group", "Group NPI"], ["individual", "Individual NPI"], ["both", "Both"]], { small: true })}
        <div class="sec-title">Your practice</div>
        <div class="row-npi">${text("group.type2_npi", "Practice Type 2 (group) NPI", { inputmode: "numeric", max: 12, ph: "10 digits", hint: "Click Look up &amp; fill: we'll fill your legal name, specialty and primary address from the national NPI Registry." })}<button class="btn btn-ghost btn-small" type="button" data-npi="group.type2_npi">Look up &amp; fill</button></div><div class="npi-out" id="npi-${fid("group.type2_npi")}"></div>${groupReviewBox()}
        <button class="btn-link" type="button" data-npifind="group">Don't know it? Search the NPI Registry</button><div id="npifind-group"></div>
        ${text("group.legal_name", "Practice legal business name", { ac: "organization" })}
        ${text("group.specialty", "Specialty of the group", { list: "dl-spec" })}
        ${text("group.go_live_date", "When would you like your go-live date?", { type: "date", min: S.earliest_go_live, hint: `Cannot be within 10 business days of submitting. Earliest available: <b>${fmtDate(S.earliest_go_live)}</b>.` })}
        <div class="sec-title">Billing contacts</div>
        <div class="row">${text("contacts.primary.first", "Primary billing contact · first name")}${text("contacts.primary.last", "Last name")}</div>
        <div class="row">${text("contacts.primary.email", "Email", { type: "email", ph: "ex: myname@example.com" })}${text("contacts.primary.phone", "Phone", { type: "tel", ph: "(000) 000-0000" })}</div>
        <div class="row">${text("contacts.secondary.first", "Secondary billing contact · first name")}${text("contacts.secondary.last", "Last name")}</div>
        <div class="row">${text("contacts.secondary.email", "Email", { type: "email", ph: "ex: myname@example.com" })}${text("contacts.secondary.phone", "Phone", { type: "tel", ph: "(000) 000-0000" })}</div>
        <datalist id="dl-spec">${(L.specialties || []).map((x) => `<option value="${esc(x)}">`).join("")}</datalist>`;
    },
    4() {
      const uses = get("systems.uses_clearinghouse");
      return `${eb(4)}<h1>Systems access</h1>
        ${chips("systems.pm_emr_access", "Do you have login access to your PM/EMR system?", YN, { small: true, yn: true })}
        ${chips("systems.payer_portal_access", "Do you have login access to your payer insurance websites? (required before go-live)", YN, { small: true, yn: true })}
        ${chips("systems.uses_clearinghouse", "Do you currently use a clearinghouse?", YN, { small: true, yn: true })}
        ${uses === "Y" ? chips("systems.clearinghouse_access", "Do you have login access to your clearinghouse? (required before go-live)", YN, { small: true, yn: true })
          + text("systems.clearinghouse_name", "Which clearinghouse?", { list: "dl-ch" })
          + (get("systems.clearinghouse_access") === "Y" ? text("systems.clearinghouse_login_holder", "Who holds the clearinghouse login?", { ph: "Name and role, e.g. Jane Doe, office manager" }) : "")
          + `<div class="secnote">🔐 <b>Please don't enter any usernames or passwords here.</b> Your Continuant Healthcare Solutions team will set up secure access with the login holder at kickoff.</div>` : ""}
        ${uses === "N" ? `<div class="callout">No problem. Your RCM team will help you choose and set up a clearinghouse.</div>` : ""}
        ${text("systems.pm_emr", "Which practice management and/or EMR system do you use?", { list: "dl-ehr" })}
        <datalist id="dl-ehr">${(L.ehrs || []).map((x) => `<option value="${esc(x)}">`).join("")}</datalist>
        <datalist id="dl-ch">${(L.clearinghouses || []).map((x) => `<option value="${esc(x)}">`).join("")}</datalist>`;
    },
    3() {
      return `${eb(3)}<h1>Insurance payers</h1>
        ${chips("payers.fee_schedules", "Do you have your payers' fee schedules, or access to them?", YNU, { small: true })}
        ${yn("payers.in_network_text", "Are you in network with any insurance payers today?", "Which payers are you in network with?", { area: true, max: 5000, detailHint: "One per line is easiest, e.g. Medicare (Novitas), Texas Medicaid, BCBS of Texas, Aetna, Cigna, UnitedHealthcare.", noHint: "Got it: none yet." })}`;
    },
    5() {
      return `${eb(5)}<h1>Billing processes</h1>
        ${chips("billing.billing_rules_engine", "Do you use a billing rules engine?", YN, { small: true, yn: true })}
        ${chips("billing.coding_rules_engine", "Do you have a coding rules engine set up?", YN, { small: true, yn: true })}
        ${chips("billing.claims_timing", "How often do you submit claims?", [["daily", "Daily"], ["weekly", "Weekly"], ["other", "Other"]], { small: true })}
        ${get("billing.claims_timing") === "other" ? text("billing.claims_timing_other", "Describe your claims submission timing", { area: true, max: 500 }) : ""}
        ${yn("billing.procedure_summary", "Do you have a current standard billing procedure?", "Briefly describe it", { area: true, max: 5000, detailHint: "Who enters charges, how often, who works denials today.", noHint: "Got it. We'll set one up with you." })}
        <div class="sec-title">Your goals</div>
        <p class="muted">What are the three most important things you want from this partnership with Continuant Healthcare Solutions in the first 90 days?${R}</p>
        ${[0, 1, 2].map((i) => text(`billing.objectives.${i}`, `Objective ${i + 1}`, { max: 1000 })).join("")}`;
    },
    2() {
      const over = !!get("providers.over_10");
      let rows = get("providers.list") || [];
      if (!rows.length) { rows = [{ name: "", npi: "", ptan: "" }]; set("providers.list", rows); }
      return `${eb(2)}<h1>Providers</h1>
        ${wrap("providers.over_10", "Do you have more than 10 providers?", `<div class="chips small yn" role="radiogroup">${YN.map(([v, l]) => `<button type="button" class="chip" role="radio" data-over10="1" data-val="${v}" aria-pressed="${(v === "Y") === over}">${l}</button>`).join("")}</div>`, "", false)}
        ${over ? uploadBox("provider_roster", "Upload your provider roster", "Include each provider's name, NPI and individual Medicare PTAN.") : ""}
        <p class="lead">${over ? "You can also list a few providers here (optional)." : "List your current providers. Type the NPI and click Look up to fill the name, or search by name."}</p>
        <div class="prow-head"><span>Provider name${R}</span><span>Provider NPI${R}</span><span>Medicare PTAN${R}</span><span></span></div>
        ${rows.map((r, i) => `<div class="prow">
            ${cell(`providers.list.${i}.name`, "Provider name", "Full name")}
            <div class="prow-npi">${cell(`providers.list.${i}.npi`, "Provider NPI", "10 digits", "numeric")}<button class="btn-link" type="button" data-npi="providers.list.${i}.npi" data-prov="${i}" title="Look up in the NPI Registry">Look up</button></div>
            ${cell(`providers.list.${i}.ptan`, "Provider PTAN", "PTAN or N/A")}
            <button class="btn-link" type="button" data-delrow="${i}" ${rows.length < 2 ? "disabled" : ""} aria-label="Remove provider ${i + 1}">✕</button></div>
            <div class="npi-out" id="npi-${fid(`providers.list.${i}.npi`)}"></div>${provReviewBox(i)}
            ${r.npi ? "" : `<button class="btn-link" type="button" data-npifind="${i}">Don't know the NPI? Search by name</button><div id="npifind-${i}"></div>`}`).join("")}
        <div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="addprov" ${rows.length >= 10 ? "disabled" : ""}>+ Add provider</button></div>
        <p class="hint">No individual Medicare PTAN yet? Type N/A.</p>`;
    },
    8() {
      const n = { "1": 1, "2": 2, "3": 3, "4+": 3 }[get("group.location_count")] || 1;
      syncPrimaryFromNpi();
      return `${eb(8)}<h1>Locations, tax ID &amp; documents</h1>
        <p class="lead">Last section! Have your TIN, W-9 and IRS EIN letter handy.</p>
        ${chips("group.location_count", "How many locations do you have?", [["1", "1"], ["2", "2"], ["3", "3"], ["4+", "4+"]], { small: true })}
        ${Array.from({ length: n }, (_, i) => address(i)).join("")}
        ${get("group.location_count") === "4+" ? uploadBox("address_file", "With 4+ locations, please upload an address file including the group NPI for each location") : ""}
        <div class="sec-title">Tax ID &amp; Medicare</div>
        ${wrap("group.tin", 'Practice TIN <span class="lock" title="Encrypted">🔒</span>', `<input id="f-group-tin" data-tin="1" type="text" inputmode="numeric" maxlength="11" autocomplete="off" placeholder="${S.tin_on_file ? "On file " + esc(S.tin_masked) + " · type to replace" : "12-3456789"}" value="${pendingTin !== null ? esc(pendingTin) : ""}">`, "Stored encrypted. Only the last 4 digits are ever shown back.")}
        ${yn("group.medicare_group_ptan", "Does the group have a Medicare group PTAN?", "Medicare group PTAN", { max: 20, ph: "Letters / numbers", noHint: "Got it: no group PTAN yet." })}
        <div class="sec-title">Documents</div>
        ${uploadBox("w9", "Please provide your W-9")}
        ${uploadBox("ein_letter", "EIN / IRS letter", "IRS CP-575 or 147C letter.")}`;
    },
    6() {
      const e = S.errors || {};
      const n = Object.keys(e).length;
      const g = A.group || {}, c = A.contacts || {}, sy = A.systems || {}, b = A.billing || {};
      const lab = { brand_new: "Brand new group", established_cred_billing: "Established, CHS credentialing + billing", established_billing_only: "Established, CHS billing only", Y: "Yes", N: "No", U: "Not sure", group: "Group NPI", individual: "Individual NPI", both: "Both", daily: "Daily", weekly: "Weekly", other: "Other" };
      const L2 = (v) => lab[v] || v || "—";
      const up = (k) => ((S.uploads || []).find((u) => u.kind === k) || {}).name || "—";
      const sec = (s, kv) => {
        const cnt = Object.keys(e).filter((k) => stepOf(k) === s).length;
        return `<div class="review-sec"><div class="head"><h3>${STEPS[s]}</h3>${cnt ? `<span class="pill bad">${cnt} to fix</span>` : '<span class="pill ok">Complete</span>'}<button class="btn btn-ghost btn-small" type="button" data-goto="${s}">Edit</button></div><dl class="kv">${kv.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v || "—")}</dd>`).join("")}</dl></div>`;
      };
      const blocks = {
        1: [["Group", L2(g.group_type)], ["CHS credentialing", L2(g.pps_credentialing)], ["Treats Medicare", L2(g.treats_medicare)], ["Facility charges", L2(g.bills_facility_charges)],
          ["Bills under", L2(g.billing_npi_mode)], ["Type 2 NPI", g.type2_npi], ["Legal name", g.legal_name], ["Specialty", g.specialty], ["Go-live date", fmtDate(g.go_live_date)],
          ["Primary billing contact", `${c.primary?.first || ""} ${c.primary?.last || ""} · ${c.primary?.email || ""} · ${c.primary?.phone || ""}`],
          ["Secondary billing contact", `${c.secondary?.first || ""} ${c.secondary?.last || ""} · ${c.secondary?.email || ""} · ${c.secondary?.phone || ""}`]],
        4: [["PM/EMR login access", L2(sy.pm_emr_access)], ["Payer website access", L2(sy.payer_portal_access)], ["Uses a clearinghouse", L2(sy.uses_clearinghouse)],
          ...(sy.uses_clearinghouse === "Y" ? [["Clearinghouse", sy.clearinghouse_name], ["Clearinghouse access", L2(sy.clearinghouse_access)], ["Login holder", sy.clearinghouse_login_holder]] : []), ["PM / EMR", sy.pm_emr]],
        3: [["Fee schedules", L2(A.payers?.fee_schedules)], ["In-network payers", isNA(A.payers?.in_network_text) ? "None yet" : A.payers?.in_network_text]],
        5: [["Billing rules engine", L2(b.billing_rules_engine)], ["Coding rules engine", L2(b.coding_rules_engine)], ["Claims timing", L2(b.claims_timing) + (b.claims_timing === "other" ? ` (${b.claims_timing_other || ""})` : "")],
          ["Billing procedure", isNA(b.procedure_summary) ? "None yet" : b.procedure_summary], ...(b.objectives || []).map((o, i) => [`Objective ${i + 1}`, o])],
        2: [...(A.providers?.list || []).filter((p) => p.name || p.npi).map((p, i) => [`Provider ${i + 1}`, `${p.name} · NPI ${p.npi} · PTAN ${p.ptan}`]), ...(A.providers?.over_10 ? [["Roster", up("provider_roster")]] : [])],
        8: [["Locations", g.location_count], ...(A.locations || []).map((l, i) => [i ? `Address ${i + 1}` : "Primary facility", `${l.street1 || ""} ${l.street2 || ""}, ${l.city || ""}, ${l.state || ""} ${l.zip || ""}${l.county ? " · " + l.county + " County" : ""} · NPI ${l.group_npi || ""}`]),
          ...(g.location_count === "4+" ? [["Address file", up("address_file")]] : []), ["Practice TIN", S.tin_masked || "—"], ["Medicare group PTAN", isNA(g.medicare_group_ptan) ? "None" : g.medicare_group_ptan],
          ["W-9", up("w9")], ["EIN / IRS letter", up("ein_letter")]],
      };
      return `<p class="eyebrow">Almost done</p><h1>Review &amp; submit</h1>
        <p class="lead">Check your answers. Nothing is sent to Continuant Healthcare Solutions until you click Submit.</p>
        ${n ? `<div class="err-list"><b>${n} answer${n > 1 ? "s" : ""} still need attention</b> before you can submit. Use Edit to jump to each section.</div>` : ""}
        ${ORDER.map((s) => sec(s, blocks[s])).join("")}
        <div class="btn-row"><button class="btn btn-primary" type="button" id="submit" ${n ? "disabled" : ""}>Submit</button></div>
        <p class="mt"><span class="hipaa">🛡️ HIPAA-conscious · encrypted TIN · private uploads</span></p>
        ${KUI.paySection(S, { project: "RCM setup" })}`;
    },
    7() {
      return `<div class="center"><div class="emoji">✅</div><h1>Thank you! Your RCM onboarding form is submitted.</h1>
        <p class="lead">Your Continuant Healthcare Solutions team will verify everything and walk through next steps and go-live timing with you at kickoff. We'll set up secure system access with your login holders then; please don't email passwords.</p>
        <p class="muted">Submitted ${esc(new Date(S.submitted_at || Date.now()).toLocaleString())}</p></div>
        ${KUI.paySection(S, { project: "RCM setup" })}`;
    },
  };
  function cell(path, label, ph, im) {
    const v = get(path) ?? "";
    return `<div class="field tight" data-field="${esc(path)}"><input aria-label="${esc(label)}" id="${fid(path)}" data-path="${esc(path)}" type="text" value="${esc(v)}" placeholder="${esc(ph)}" ${im ? `inputmode="${im}"` : ""} maxlength="120" autocomplete="off"><div class="err" data-err="${esc(path)}"></div></div>`;
  }
  /* Mirrors rcm_app/validation.py STEP_OF_PREFIX (first match wins). */
  const PREFIX = [["npi_review.group", 1], ["npi_review.providers", 2], ["group.location_count", 8], ["group.tin", 8], ["group.medicare_group_ptan", 8], ["locations.", 8], ["uploads.address_file", 8], ["uploads.w9", 8], ["uploads.ein_letter", 8],
    ["group.", 1], ["contacts.", 1], ["providers.", 2], ["uploads.provider_roster", 2], ["payers.", 3], ["systems.", 4], ["billing.", 5]];
  const stepOf = (p) => (PREFIX.find(([pre]) => p.startsWith(pre)) || [0, 0])[1];
  const fmtDate = KUI.fmtDate;

  // ----------------------------------------------------------------- lookups (shared ZIP / address check; NPI here)
  const LCTX = { api: (m, p, b) => api(m, p, b), get: (p) => get(p), set: (p, v) => set(p, v), save: async () => { dirty = true; await saveNow(); },
    render: (k) => render(k), toast: (m) => toast(m), fid: (p) => fid(p), countyPath: (base) => (/^locations\.\d+$/.test(base) ? `${base}.county` : null) };
  let npiLocPendingSave = false;
  function syncPrimaryFromNpi() {
    if (KUI.syncPrimaryLocationFromNpiReview(LCTX, { practiceName: get("group.legal_name") || "", npi: get("group.npi") || "", countPath: "group.location_count" })) npiLocPendingSave = true;
  }
  async function maybeFillPrimaryCounty() {
    if (!(await KUI.fillCountyFromZip(LCTX, "locations.0"))) return;
    dirty = true; await saveNow();
    const el = document.getElementById(fid("locations.0.county"));
    const v = get("locations.0.county") || "";
    if (el) el.value = v;
  }
  const cap = (w) => (/^(LLC|PLLC|PC|PA|INC|LLP|MD|DO|NP|PT)$/i.test(w) ? w.toUpperCase() : w.charAt(0) + w.slice(1).toLowerCase());
  const groupReviewOpts = () => ({ key: "group", kind: "group", reviewPath: "npi_review.group", currentNpi: get("group.type2_npi"), states: L.states || [],
    mirrors: { name: "group.legal_name", street1: "locations.0.street1", street2: "locations.0.street2", city: "locations.0.city", state: "locations.0.state", zip: "locations.0.zip" } });
  const provReviewOpts = (i) => ({ key: "p" + i, kind: "provider", reviewPath: `npi_review.providers.${i}`, currentNpi: get(`providers.list.${i}.npi`),
    mirrors: { name: `providers.list.${i}.name` } });
  const groupReviewBox = () => KUI.npiReviewPanel(get("npi_review.group"), groupReviewOpts());
  const provReviewBox = (i) => KUI.npiReviewPanel((get("npi_review.providers") || [])[i], provReviewOpts(i));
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
        if (!ent.name) ent.name = get("group.legal_name") || "";
        if (!ent.street1) { ent.street1 = l0.street1 || ""; ent.street2 = l0.street2 || ""; ent.city = l0.city || ""; ent.state = l0.state || ""; ent.zip = l0.zip || ""; }
      } else {
        if (!ent.name) ent.name = get(`providers.list.${i}.name`) || "";
      }
      r.entered = ent;
    }
    set(path, r);
    if (val === "Y") {
      const f = r.found || {};
      if (group) {
        const name = KUI.titleOrgName(f.name || "");
        if (name) set("group.legal_name", name);
        if (f.taxonomy_desc) set("group.specialty", f.taxonomy_desc);
        KUI.applyNpiPracticeAddress(LCTX, f, { npi: r.npi, countPath: "group.location_count", addressLabel: "primary address", nameIfBlank: name });
      } else {
        const nm = `${f.first || ""} ${f.last || ""}`.replace(/\b\w+/g, cap) + (f.credential ? `, ${f.credential}` : "");
        if (nm.trim()) set(`providers.list.${i}.name`, nm.trim());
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
      if (d.result !== "found") { if (out) out.textContent = d.result === "not_found" ? "Not found in the NPI Registry. Please double-check the number." : "Registry lookup unavailable right now."; return; }
      if (btn.dataset.prov !== undefined) {
        const i = +btn.dataset.prov;
        if (d.enumeration_type !== "NPI-1") { if (out) out.textContent = "That's an organization (Type 2) NPI. Enter the provider's individual NPI."; return; }
        const list = get("npi_review.providers") || []; list[i] = { npi, found: KUI.snapshotNpiFound(d), correct: "", note: "", entered: {} };
        set("npi_review.providers", list); dirty = true; await saveNow(); render(true);
        toast(`Found ${d.name}. Please confirm whether this information is correct.`);
      } else {
        if (d.enumeration_type !== "NPI-2") { if (out) out.textContent = `NPI Registry: ${d.name} is an individual NPI. Please enter the group (organization, Type 2) NPI.`; return; }
        set("npi_review.group", { npi, found: KUI.snapshotNpiFound(d), correct: "", note: "", entered: {} });
        dirty = true; await saveNow(); render(true);
        toast(`Found ${d.name}. Please confirm whether this information is correct.`);
      }
    } catch (e) { toast(e.message); } finally { btn.disabled = false; }
  }
  function npiFind(btn) {
    const which = btn.dataset.npifind, box = document.getElementById("npifind-" + which);
    if (!box) return;
    const st = get("locations.0.state") || "";
    if (which === "group") {
      box.innerHTML = `<div class="findrow"><input type="search" id="nf-org" placeholder="Practice / organization name" value="${esc(get("group.legal_name") || S.invited_practice || "")}"><input type="text" id="nf-st" maxlength="2" placeholder="State" value="${esc(st)}"><button class="btn btn-ghost btn-small" type="button" data-npigo="group">Search</button></div><div id="nf-res-group"></div>`;
    } else {
      const nm = (get(`providers.list.${which}.name`) || "").split(/\s+/);
      box.innerHTML = `<div class="findrow"><input type="text" id="nf-first-${which}" placeholder="First name" value="${esc(nm.length > 1 ? nm[0] : "")}"><input type="text" id="nf-last-${which}" placeholder="Last name" value="${esc(nm.length > 1 ? nm[nm.length - 1].replace(/,.*/, "") : nm[0] || "")}"><input type="text" id="nf-st-${which}" maxlength="2" placeholder="State" value="${esc(st)}"><button class="btn btn-ghost btn-small" type="button" data-npigo="${which}">Search</button></div><div id="nf-res-${which}"></div>`;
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
    const which = btn.dataset.npipick, path = which === "group" ? "group.type2_npi" : `providers.list.${which}.npi`;
    set(path, btn.dataset.npival); dirty = true; await saveNow(); render(true);
    const b = document.querySelector(`[data-npi="${CSS.escape(path)}"]`); if (b) npiLookup(b);
  }

  // ----------------------------------------------------------------- render / errors / navigation
  function render(keepScroll) {
    const y = window.scrollY;
    $("#card").innerHTML = views[step]();
    if (npiLocPendingSave) { npiLocPendingSave = false; dirty = true; saveNow(); }
    if (step === 8) maybeFillPrimaryCounty();
    $("#card").className = "card";
    $("#step-name").textContent = STEPS[step];
    $("#step-count").textContent = isSec(step) ? `Section ${rank(step)} of ${ORDER.length}` : "";
    paintProgress();
    const nav = $("#nav");
    nav.classList.toggle("hidden", step === DONE);
    $("#back").style.visibility = step === 0 ? "hidden" : "visible";
    $("#next").textContent = step === 0 ? "Let's start" : step === LAST ? "Review" : "Next";
    $("#next").classList.toggle("hidden", step === REVIEW);
    $("#later").classList.toggle("hidden", step === REVIEW || step === DONE);
    refreshErrors();
    if (go.anchor) { const el = document.getElementById(go.anchor); go.anchor = null; if (el) { el.scrollIntoView({ block: "start" }); return; } }
    window.scrollTo(0, keepScroll ? y : 0);
  }
  function refreshErrors() {
    document.querySelectorAll("[data-err]").forEach((el) => {
      const p = el.dataset.err, m = errOf(p), show = m && shownErr.has(stepOf(p));
      el.textContent = show ? m : "";
      el.closest(".field")?.classList.toggle("has-err", !!show);
    });
  }
  async function go(to, forward) {
    if (busy) return;
    busy = true;
    try {
      dirty = true; await saveNow();
      if (forward && isSec(step)) {
        const bad = Object.keys(S.errors || {}).filter((k) => stepOf(k) === step);
        if (bad.length) {
          shownErr.add(step); refreshErrors();
          const el = document.querySelector(`[data-field="${CSS.escape(bad[0])}"]`);
          if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
          toast(`${bad.length} answer${bad.length > 1 ? "s" : ""} on this page need attention.`);
          return;
        }
      }
      step = to;
      if (S.status === "draft") { dirty = true; await saveNow(); }
      const d = await api("GET", ""); absorb(d, true);
      if (step === REVIEW) ORDER.forEach((s) => shownErr.add(s));
      render();
    } catch (e) { toast(e.message); } finally { busy = false; }
  }
  function toast(msg) { const t = document.createElement("div"); t.className = "toast"; t.textContent = msg; document.body.appendChild(t); setTimeout(() => t.remove(), 3200); }
  async function saveRecap(confirmed, correction) {
    try { const d = await api("PUT", "/recap-confirm", { confirmed, correction }); S.recap = d.recap; } catch (e) { toast(e.message); }
  }

  document.addEventListener("input", (ev) => {
    const el = ev.target;
    if (el.dataset.path) { set(el.dataset.path, el.value); if (el.dataset.npiMirror) set(el.dataset.npiMirror, el.value); queueSave(); if (/^locations\.\d+\.zip$/.test(el.dataset.path)) KUI.zipAutofill(LCTX, el.dataset.path, el.value); }
    else if (el.dataset.tin) { pendingTin = el.value; queueSave(); }
    else if (el.dataset.recapnote) { recapNote = el.value; clearTimeout(recapTimer); recapTimer = setTimeout(() => saveRecap("N", recapNote), 900); }
  });
  document.addEventListener("change", async (ev) => {
    const el = ev.target;
    if (el.dataset.path && el.tagName === "SELECT") { set(el.dataset.path, el.value); if (el.dataset.npiMirror) set(el.dataset.npiMirror, el.value); queueSave(); return; }
    if (el.dataset.upload) {
      const f = el.files[0]; if (!f) return;
      if (f.size > (L.max_upload_mb || 10) * 1048576) return toast("That file is larger than 10 MB.");
      const fd = new FormData(); fd.append("file", f);
      setSave("saving", "Uploading…");
      try { dirty = true; await saveNow(); const d = await api("POST", `/uploads?kind=${encodeURIComponent(el.dataset.upload)}`, fd, true); absorb(d, false); setSave("saved", "Uploaded"); render(true); }
      catch (e) { setSave("error", "Upload failed"); toast(e.message); el.value = ""; }
    }
  });
  document.addEventListener("click", async (ev) => {
    const t = ev.target.closest("button"); if (!t) return;
    if (t.dataset.choice) { set(t.dataset.choice, t.dataset.val); dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.over10) { set("providers.over_10", t.dataset.val === "Y"); dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.yn) {
      const p = t.dataset.yn, cur = get(p) || "";
      if (t.dataset.val === "N") { delete YNS[p]; set(p, "N/A"); }
      else { YNS[p] = "Y"; if (isNA(cur)) set(p, ""); }
      dirty = true; await saveNow(); render(true);
      if (t.dataset.val === "Y") { const el = document.getElementById(fid(p)); if (el) el.focus(); }
      return;
    }
    if (t.dataset.locnpi !== undefined) {
      const p = `locations.${t.dataset.locnpi}.group_npi`, g = get("group.type2_npi") || "";
      if (t.dataset.val === "Y") { if (!g) return toast("Enter the practice Type 2 NPI in section 1 first."); delete YNS[p]; set(p, g); }
      else { YNS[p] = "N"; if ((get(p) || "") === g) set(p, ""); }
      dirty = true; await saveNow(); render(true); return;
    }
    if (t.dataset.recap) { await saveRecap(t.dataset.recap, t.dataset.recap === "N" ? (recapNote ?? S.recap?.correction ?? "") : ""); render(true); return; }
    if (t.dataset.pay || t.dataset.payfull || t.dataset.invoice) return KUI.startPay(t, api, toast);
    if (t.dataset.gopay) { go.anchor = "pay"; return go(REVIEW); }
    if (t.dataset.verify) return KUI.verifyAddress(LCTX, t);
    if (t.dataset.useaddr) return KUI.useAddress(LCTX);
    if (t.dataset.npifind) return npiFind(t);
    if (t.dataset.npigo) return npiGo(t);
    if (t.dataset.npipick) return npiPick(t);
    if (t.dataset.npicorrect) return npiConfirm(t.dataset.npicorrect, t.dataset.val);
    if (t.dataset.npi) return npiLookup(t);
    if (t.dataset.goto) return go(+t.dataset.goto);
    if (t.dataset.delrow) { const rows = get("providers.list"); rows.splice(+t.dataset.delrow, 1); dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.unupload) { try { const d = await api("DELETE", `/uploads/${t.dataset.unupload}`); absorb(d, false); render(true); } catch (e) { toast(e.message); } return; }
    switch (t.id) {
      case "skip-payment": {
        t.disabled = true;
        try {
          const d = await api("POST", "/invoice/skip");
          absorb(d, false);
          toast("You skipped payment for now. We'll send the invoice later.");
          return go(nextOf(step), true);
        } catch (e) { toast(e.message); t.disabled = false; }
        return;
      }
      case "next": return go(nextOf(step), true);
      case "back": return go(prevOf(step));
      case "addprov": { const rows = get("providers.list") || []; if (rows.length < 10) rows.push({ name: "", npi: "", ptan: "" }); set("providers.list", rows); render(true); return; }
      case "copy": try { await navigator.clipboard.writeText(S.resume_link); toast("Link copied"); } catch { toast("Copy the link shown above"); } return;
      case "later": {
        dirty = true; await saveNow();
        $("#card").insertAdjacentHTML("afterbegin", `<div class="resume" id="later-box"><b>Saved.</b> Come back any time with your private link:<br><code>${esc(S.resume_link)}</code><div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="copy">Copy link</button></div></div>`);
        window.scrollTo(0, 0); return;
      }
      case "submit": {
        t.disabled = true;
        try { await saveNow(); const d = await api("POST", "/submit", {}); absorb(d, true); step = DONE; render(); }
        catch (e) {
          if (e.status === 422 && e.data) { S.errors = e.data.errors; ORDER.forEach((s) => shownErr.add(s)); render(true); toast(e.message); }
          else { toast(e.message); t.disabled = false; }
        }
      }
    }
  });
  document.addEventListener("visibilitychange", async () => {
    if (document.hidden) { saveNow(); return; }
    if (S.payments && (step === REVIEW || step === DONE)) { try { const d = await api("GET", ""); S.payments = d.payments; render(true); } catch { /* ignore */ } }
  });

  (async () => {
    try {
      [L, S] = await Promise.all([fetch("/rcm/api/lists").then((r) => r.json()), api("GET", "")]);
      A = S.answers;
      const cur = S.current_step || 0;
      step = S.status !== "draft" ? DONE : ([0, REVIEW, ...ORDER].includes(cur) ? cur : 0);
      if (S.status === "draft" && S.recap && !S.recap.confirmed) step = 0;   // show the agreement recap until it is confirmed
      setSave("saved", S.status === "draft" ? "Your answers save automatically" : "Submitted");
      render();
    } catch (e) { fatal(e.message); }
  })();
})();
