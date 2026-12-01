/* Shared wizard components for both onboarding forms (Credentialing Kickoff /cred and RCM Onboarding /rcm):
   completion bar, Executive Summary Qwilr recap, invoice & payment section (with the quick-pay pay-in-full option)
   and the ZIP / address-check lookups. Each wizard passes a small context object; nothing here holds form data. */
(() => {
  "use strict";
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const money = (v) => v == null ? "" : "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: Number(v) % 1 ? 2 : 0, maximumFractionDigits: 2 });
  const cents = (c) => money((c || 0) / 100);
  const longDate = (iso) => { if (!iso) return ""; const [y, m, d] = iso.slice(0, 10).split("-").map(Number); return new Date(y, m - 1, d).toLocaleDateString("en-US", { month: "long", day: "numeric", year: "numeric" }); };
  const fmtDate = (iso) => { if (!iso) return "—"; const [y, m, d] = iso.slice(0, 10).split("-"); return `${m}-${d}-${y}`; };
  const $ = (s) => document.querySelector(s);

  /* Easy-to-read completion bar: big percentage, a friendly line and one dot per section (click to jump). */
  function paintProgress({ S, order, steps, step, done100 }) {
    const pct = done100 ? 100 : Math.max(0, Math.min(100, S.completeness_pct || 0));
    $("#bar").style.width = Math.max(pct, 3) + "%";
    if (!$("#pct")) return;
    $("#pct").textContent = pct + "%";
    const pb = document.querySelector(".progress.big"); if (pb) pb.setAttribute("aria-valuenow", String(pct));
    const by = S.errors_by_step || {};
    const bad = (s) => by[s] && by[s].length;
    const done = order.filter((s) => !bad(s)).length;
    $("#sec-done").textContent = `${done} of ${order.length} sections complete`;
    $("#cheer").textContent = pct >= 100 ? "All set! 🎉" : pct >= 75 ? "Almost there!" : pct >= 50 ? "Over halfway!" : pct >= 20 ? "Great progress!" : "Great start!";
    $("#dots").innerHTML = order.map((s, i) => `<li><button type="button" class="dot-step ${bad(s) ? "" : "ok"} ${s === step ? "cur" : ""}" data-goto="${s}" title="${esc(steps[s])}" aria-label="Section ${i + 1}: ${esc(steps[s])}${bad(s) ? "" : " (complete)"}">${bad(s) ? i + 1 : "✓"}</button><span>${esc(steps[s])}</span></li>`).join("");
  }

  /* Executive Summary: bullet recap of the signed Qwilr proposal + "Did we get this right?" */
  function fallbackSentences(text, n) {
    const t = String(text || "").replace(/\s+/g, " ").trim()
      .replace(/(?:^|\s)About (?:Physician Practice Specialists|PPS|Continuant Healthcare Solutions|CHS|Metolius Health)\b.*/i, "")
      .trim();
    if (!t) return [];
    return t.split(/(?<=[.!?])\s+(?=[A-Z"'(])/).map((s) => s.trim()).filter((s) => s.length > 20).slice(0, n);
  }
  function recapSummaryHtml(r) {
    const bullets = Array.isArray(r.summary_bullets) ? r.summary_bullets.map((x) => String(x || "").trim()).filter(Boolean) : [];
    const items = bullets.length ? bullets : fallbackSentences(r.summary || "", 3);
    if (!items.length) return "";
    return `<ul class="recap-bullets">${items.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>`;
  }
  function recapPanel(S, o = {}) {
    const r = S.recap; if (!r) return "";
    const facts = [["🚀", "Project start", r.start_date ? longDate(r.start_date) : "As soon as this form is in"],
      ...(r.provider_count ? [["👩‍⚕️", o.providerLabel || "Providers", r.provider_count, r.provider_count_source === "hubspot" ? "from HubSpot" : ""]] : []),
      ...(r.payer_count ? [["🏥", "Insurance plans per provider", r.payer_count]] : []),
      ...(r.location ? [["📍", "Location", r.location]] : [])];
    const items = (r.line_items || []).map((x) => `<tr><td>${esc(x.name)}${x.qty && x.qty !== 1 ? ` <span class="muted">× ${x.qty}</span>` : ""}</td><td class="num">${money(x.line_total)}${x.billing === "monthly" ? "/mo" : ""}</td></tr>`).join("");
    const conf = r.confirmed || "";
    const p = S.payments;
    const firstDue = p && p.items ? p.items.find((x) => x.status === "due" && x.kind === "one_time") : null;
    const teaser = p && p.billed_elsewhere ? `<div class="pay-teaser">💳 Your invoice and payment options are in your ${p.billed_elsewhere === "cred" ? "Credentialing Kickoff" : "RCM Onboarding"} form.</div>`
      : p && p.items && p.items.length ? `<div class="pay-teaser">💳 ${p.quick_pay && p.quick_pay.available ? `Pay in full by ${esc(longDate(p.quick_pay.deadline))} and save ${p.quick_pay.percent}%, or pay on the regular schedule.` : firstDue ? `Your first invoice (<b>${esc(firstDue.amount)}</b>) is ready.` : "Your payment schedule is ready."} <button class="btn-link" type="button" data-gopay="1">See invoice &amp; payment options</button></div>` : "";
    const hasBullets = Array.isArray(r.summary_bullets) && r.summary_bullets.some((x) => String(x || "").trim());
    return `<div class="recap" id="recap"><p class="eyebrow">Executive Summary</p>
      ${recapSummaryHtml(r)}
      <div class="facts">${facts.map(([i, k, v, src]) => `<div class="fact"><span class="fi">${i}</span><div><small>${esc(k)}</small><b>${esc(v)}</b>${src ? `<em class="fact-src">${esc(src)}</em>` : ""}</div></div>`).join("")}</div>
      ${!hasBullets && r.goals && r.goals.length ? `<h3>Your goals</h3><ul class="ticks">${r.goals.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>` : ""}
      ${!hasBullets && r.special_notes && r.special_notes.length ? `<h3>Things we'll keep in mind</h3><ul class="notes">${r.special_notes.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>` : ""}
      ${items ? `<details class="sold"><summary>What's included in your agreement</summary><table class="sold-t"><tbody>${items}</tbody></table></details>` : ""}
      <div class="field yn-recap"><label>Did we get this right?</label><div class="chips small" role="radiogroup">${[["Y", "Yes, that's right"], ["N", "Not quite"]].map(([v, lab]) => `<button type="button" class="chip" role="radio" data-recap="${v}" aria-pressed="${conf === v}">${lab}</button>`).join("")}</div>
        ${conf === "Y" ? '<div class="hint ok-hint">Thank you! Let\'s get started.</div>' : ""}
        ${conf === "N" ? `<textarea id="recap-note" data-recapnote="1" maxlength="2000" placeholder="What should we correct? (it saves automatically)">${esc(o.note ?? r.correction ?? "")}</textarea>` : ""}</div>
      ${teaser}
    </div>`;
  }

  /* Invoice & payment section (end of the process). Quick-pay: pay the whole one-time balance now at the discount,
     shown next to the standard schedule until the deadline. Monthly maintenance is never discounted. */
  const PAYLAB = { due: ["bad", "Due now"], scheduled: ["warn", "Scheduled"], paid: ["ok", "Paid"], waiting: ["", "After project completion"], active: ["ok", "Active"], cancelled: ["", "Cancelled"] };
  function paySection(S, o = {}) {
    const p = S.payments; if (!p) return "";
    if (p.billed_elsewhere) {
      return `<div class="paybox" id="pay"><p class="eyebrow">Invoice &amp; payment</p><h2>Your payment schedule</h2>
        <p class="lead">One agreement, one invoice: your payment options are in your <b>${p.billed_elsewhere === "cred" ? "Credentialing Kickoff" : "RCM Onboarding"}</b> form (same private-link email from your Continuant Healthcare Solutions team).</p></div>`;
    }
    if (!p.items || !p.items.length) return "";
    const qp = p.quick_pay;
    const fullPaid = qp && qp.used;
    const rows = p.items.map((x) => {
      const [cls, lab] = PAYLAB[x.status] || ["", x.status];
      const canPay = p.stripe_enabled && ((x.kind === "one_time" && ["due", "scheduled"].includes(x.status)) || (x.kind === "maintenance" && x.status === "due"));
      const when = x.status === "paid" ? `Paid ${fmtDate((x.paid_at || "").slice(0, 10))}${x.paid_option === "quick_pay_full" ? " · paid in full (quick-pay)" : ""}` : x.kind === "maintenance" ? esc(x.due_label) : x.status === "due" ? "Due now" : `${esc(x.due_label)} · ${fmtDate(x.due_date)}`;
      return `<tr><td><b>${esc(x.label)}</b><div class="hint">${when}</div></td><td class="num">${esc(x.amount)}${x.kind === "maintenance" ? "/month" : ""}</td>
        <td><span class="pill ${cls}">${lab}</span></td><td>${canPay ? `<button class="btn ${x.status === "due" ? "btn-primary" : "btn-ghost"} btn-small" type="button" data-pay="${x.id}">${x.kind === "maintenance" ? "Start monthly plan" : x.status === "due" ? "Pay now" : "Pay early"}</button>` : ""}</td></tr>`;
    }).join("");
    const maint = p.items.find((x) => x.kind === "maintenance");
    const firstDue = p.items.find((x) => x.kind === "one_time" && x.status === "due");
    const terms = (S.recap && S.recap.terms) || [];
    const quick = qp && qp.available ? `<div class="pay-options">
        <div class="pay-opt best"><span class="pill ok">Save ${esc(qp.percent)}%</span><h3>Pay in full now and save ${esc(qp.percent)}%</h3>
          <p class="big-amt">${esc(qp.discounted)} <s class="muted">${esc(qp.total)}</s></p>
          <p class="hint">Pay the whole one-time balance by <b>${esc(longDate(qp.deadline))}</b> (${esc(qp.business_days)} business days after signing) and save <b>${esc(qp.savings)}</b>. Monthly fees are not discounted.</p>
          ${p.stripe_enabled ? `<button class="btn btn-primary" type="button" data-payfull="1">Pay ${esc(qp.discounted)} now</button>` : `<p class="hint">Online payment is coming soon. Tell your Continuant Healthcare Solutions team you'd like to pay in full by ${esc(longDate(qp.deadline))} to keep the discount.</p>`}</div>
        <div class="pay-opt"><span class="pill">Standard</span><h3>Pay on the regular schedule</h3>
          <p class="big-amt">${firstDue ? esc(firstDue.amount) : ""} <span class="muted">${firstDue ? "now" : ""}</span></p>
          <p class="hint">The rest follows the agreement's payment plan, shown below.</p></div></div>` : "";
    return `<div class="paybox" id="pay"><p class="eyebrow">Invoice &amp; payment</p><h2>Your payment schedule</h2>
      <p class="lead">Based on the agreement you signed. ${fullPaid ? `<b>Paid in full with your ${esc(qp.percent)}% quick-pay discount. Thank you!</b>` : p.due_now_cents ? (quick ? "Choose how you'd like to pay:" : "The first payment is due now.") : ""}</p>
      ${quick}
      <div class="tablewrap"><table class="pay-t"><tbody>${rows}</tbody></table></div>
      ${maint && maint.status === "waiting" ? `<p class="hint">Monthly fees (${esc(maint.amount)}/month) do not start until your initial ${esc(o.project || "project")} is complete. We'll let you know before the first monthly charge.</p>` : ""}
      ${p.stripe_enabled ? `<p class="hint">🔒 Payments are processed securely by Stripe in a new tab. We never see or store your card number.</p>`
        : `<div class="callout"><b>Online payment setup is coming soon.</b> Your Continuant Healthcare Solutions team will send you payment instructions. Nothing is due through this page yet.</div>`}
      ${terms.length ? `<details class="terms"><summary>Payment terms</summary><ul>${terms.map((t) => `<li>${esc(t)}</li>`).join("")}</ul></details>` : ""}
    </div>`;
  }
  async function startPay(btn, api, toast) {
    btn.disabled = true;
    const w = window.open("", "_blank");
    try {
      const d = await api("POST", btn.dataset.payfull ? "/pay-in-full/checkout" : `/payments/${encodeURIComponent(btn.dataset.pay)}/checkout`, {});
      if (w) w.location.href = d.url; else location.href = d.url;
      toast("The secure payment page opened in a new tab.");
    } catch (e) { if (w) w.close(); toast(e.message); } finally { btn.disabled = false; }
  }

  /* ZIP -> city / state / county, then "Check address". ctx: {api, get, set, save, render, toast, fid, countyPath(base)} */
  const zipTimers = {};
  function zipAutofill(ctx, path, value) {
    const z = (value || "").replace(/\D/g, "").slice(0, 5);
    if (z.length !== 5) return;
    const base = path.replace(/\.(home_)?zip$/, ""), home = /\.home_zip$/.test(path);
    clearTimeout(zipTimers[path]);
    zipTimers[path] = setTimeout(async () => {
      try {
        const d = await ctx.api("GET", `/zip/${z}`);
        if (d.result !== "found") return;
        const cityP = home ? `${base}.home_city` : `${base}.city`, stP = home ? `${base}.home_state` : `${base}.state`;
        const cP = ctx.countyPath ? ctx.countyPath(base) : null;
        let changed = false;
        if (!ctx.get(cityP)) { ctx.set(cityP, d.city); changed = true; }
        if (!ctx.get(stP)) { ctx.set(stP, d.state); changed = true; }
        if (cP && !ctx.get(cP) && d.county) { ctx.set(cP, d.county); changed = true; }
        if (changed) { await ctx.save(); ctx.render(true); ctx.toast(`📍 ${d.city}, ${d.state}${d.county ? " · " + d.county + " County" : ""} (from the ZIP)`); }
      } catch { /* lookup is a convenience only */ }
    }, 350);
  }
  let lastVerify = null;
  async function verifyAddress(ctx, btn) {
    const pre = btn.dataset.verify, out = document.getElementById("verify-" + ctx.fid(pre));
    const q = { street1: ctx.get(pre + ".street1") || "", street2: ctx.get(pre + ".street2") || "", city: ctx.get(pre + ".city") || "", state: ctx.get(pre + ".state") || "", zip: ctx.get(pre + ".zip") || "" };
    if ((q.street1 || "").length < 4) return ctx.toast("Enter the street address first.");
    btn.disabled = true; if (out) out.textContent = "Checking…";
    try {
      const d = await ctx.api("POST", "/address-verify", q);
      if (d.result !== "found") { if (out) out.innerHTML = d.result === "not_found" ? "We couldn't match that address. Please double-check it (no PO boxes for practice locations)." : "Address check is unavailable right now; you can continue."; return; }
      lastVerify = { pre, d };
      const line = `${d.street1}${d.street2 ? ", " + d.street2 : ""}, ${d.city}, ${d.state} ${d.zip}${d.county ? " · " + d.county + " County" : ""}`;
      if (out) out.innerHTML = `<div class="suggest-box">✓ ${esc(d.source)} match: <b>${esc(line)}</b> <button class="btn btn-ghost btn-small" type="button" data-useaddr="1">Use this</button></div>`;
    } catch (e) { if (out) out.textContent = e.message; } finally { btn.disabled = false; }
  }
  async function useAddress(ctx) {
    if (!lastVerify) return;
    const { pre, d } = lastVerify;
    ["street1", "street2", "city", "state", "zip"].forEach((k) => { if (d[k]) ctx.set(`${pre}.${k}`, d[k]); });
    const cP = ctx.countyPath ? ctx.countyPath(pre) : null;
    if (cP && d.county) ctx.set(cP, d.county);
    await ctx.save(); ctx.render(true); ctx.toast("Address updated.");
  }


  /* Page-one public-record matches: checkbox-style cards, whole card clickable. */
  function matchedRecordsPanel(S, selected) {
    const recs = Array.isArray(S.matched_records) ? S.matched_records : [];
    if (!recs.length) return "";
    const src = selected !== undefined ? selected : (S.answers && S.answers.matched_records_selected);
    const sel = Array.isArray(src) ? src.map(String) : [];
    const none = sel.length === 1 && sel[0] === "none";
    const cards = recs.map((r) => {
      const npi = String(r.npi || "");
      const on = !none && sel.includes(npi);
      const name = r.name ? `<span class="rs-name">${esc(r.name)}</span>` : "";
      const addr = r.address ? `<span class="rs-addr">${esc(r.address)}</span>` : "";
      const tax = r.taxonomy ? `<span class="rs-tax"><span class="rs-lab">Specialty in the registry</span> ${esc(r.taxonomy)}</span>` : "";
      return `<button type="button" class="record-card" role="checkbox" aria-checked="${on}" data-record="${esc(npi)}">
        <span class="rs-check" aria-hidden="true"></span>
        <span class="rs-body"><b>Organization NPI ${esc(npi)}</b>${name}${addr}${tax}</span>
      </button>`;
    }).join("");
    return `<div class="record-select" id="record-select">
      <p class="rs-prompt">Select which record(s) are yours. <span class="hint">(Select all that apply)</span></p>
      <div class="record-cards" role="group" aria-label="Select which record(s) are yours.">
        ${cards}
        <button type="button" class="record-card none" role="checkbox" aria-checked="${none}" data-record="none">
          <span class="rs-check" aria-hidden="true"></span>
          <span class="rs-body"><b>None of these are mine</b></span>
        </button>
      </div>
    </div>`;
  }

  /* Page-one practice locations: known/matched addresses as multi-select cards + "Other / add a location" with free text. */
  function locationChoicesPanel(S, selected, other) {
    const locs = Array.isArray(S.matched_locations) ? S.matched_locations : [];
    if (!locs.length) return "";
    const src = selected !== undefined ? selected : (S.answers && S.answers.practice_locations_selected);
    const sel = Array.isArray(src) ? src.map(String) : [];
    const oth = other !== undefined ? other : ((S.answers && S.answers.practice_locations_other) || "");
    const otherOn = sel.includes("other");
    const cards = locs.map((l) => {
      const on = sel.includes(String(l.id));
      const lab = l.label ? `<b>${esc(l.label)}</b><span class="rs-addr">${esc(l.address)}</span>` : `<b>${esc(l.address)}</b>`;
      const srcl = l.source && !(l.label && l.label.toLowerCase().includes(String(l.source).toLowerCase())) ? `<span class="rs-tax"><span class="rs-lab">Found in</span> ${esc(l.source)}</span>` : "";
      return `<button type="button" class="record-card" role="checkbox" aria-checked="${on}" data-location="${esc(l.id)}">
        <span class="rs-check" aria-hidden="true"></span><span class="rs-body">${lab}${srcl}</span></button>`;
    }).join("");
    return `<div class="record-select loc-select" id="location-select">
      <p class="rs-prompt">Which practice location(s) will we be credentialing? <span class="hint">(Select all that apply)</span></p>
      <div class="record-cards" role="group" aria-label="Which practice location(s) will we be credentialing?">
        ${cards}
        <button type="button" class="record-card other" role="checkbox" aria-checked="${otherOn}" data-location="other">
          <span class="rs-check" aria-hidden="true"></span>
          <span class="rs-body"><b>Other / add a location</b><span class="rs-addr">A different address, or an additional location</span></span>
        </button>
      </div>
      ${otherOn ? `<div class="field loc-other"><label for="loc-other">Address of the other location(s)</label>
        <textarea id="loc-other" data-path="practice_locations_other" maxlength="1000" placeholder="Street, city, state, ZIP (one per line)">${esc(oth)}</textarea></div>` : ""}
    </div>`;
  }

  window.KickoffUI = { locationChoicesPanel,  esc, money, cents, longDate, fmtDate, paintProgress, recapPanel, paySection, startPay, zipAutofill, verifyAddress, useAddress, matchedRecordsPanel };
})();
