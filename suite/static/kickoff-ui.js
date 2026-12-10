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
    const skipped = new Set((S.skipped_steps || []).map(Number));
    const stillN = (S.still_needed || []).filter((x) => skipped.has(+x.step) || bad(x.step)).length;
    const stillLabel = stillN ? ` · <span class="still-count">${stillN} still needed</span>` : "";
    $("#sec-done").innerHTML = `${done} of ${order.length} sections complete${stillLabel}`;
    $("#cheer").textContent = pct >= 100 ? "All set! 🎉" : pct >= 75 ? "Almost there!" : pct >= 50 ? "Over halfway!" : pct >= 20 ? "Great progress!" : "Great start!";
    $("#dots").innerHTML = order.map((s, i) => {
      const still = bad(s) && (skipped.has(s) || skipped.size);
      return `<li><button type="button" class="dot-step ${bad(s) ? (skipped.has(s) ? "still" : "") : "ok"} ${s === step ? "cur" : ""}" data-goto="${s}" title="${esc(steps[s])}${still ? " — still needed" : ""}" aria-label="Section ${i + 1}: ${esc(steps[s])}${bad(s) ? (skipped.has(s) ? " (still needed)" : "") : " (complete)"}">${bad(s) ? i + 1 : "✓"}</button><span>${esc(steps[s])}</span></li>`;
    }).join("");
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
    const fp = p && p.first_payment;
    const teaser = p && p.billed_elsewhere ? `<div class="pay-teaser">💳 Your invoice is in your ${p.billed_elsewhere === "cred" ? "Credentialing Kickoff" : "RCM Onboarding"} form.</div>`
      : fp && fp.paid ? `<div class="pay-teaser">💳 Your first invoice is paid. Thank you. <button class="btn-link" type="button" data-gopay="1">See invoice</button></div>`
      : fp && fp.available ? `<div class="pay-teaser">💳 ${fp.quick_pay && fp.quick_pay.available ? `Your first invoice is <b>${esc(fp.due_now)}</b>. Pay the full project fee by ${esc(longDate(fp.quick_pay.deadline))} and save ${esc(fp.quick_pay.percent)}%.` : `Your first invoice (<b>${esc(fp.due_now)}</b>) is ready.`} <button class="btn-link" type="button" data-gopay="1">See invoice &amp; payment options</button></div>`
      : fp && fp.reason === "no_setup_due" ? `<div class="pay-teaser">💳 There is no setup or initial payment due on your agreement. <button class="btn-link" type="button" data-gopay="1">See invoice</button></div>`
      : "";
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

  /* Welcome / purchase confirmation: the signed Qwilr lines, prices, and key terms, with an explicit confirm
     or "Something looks wrong" (which flags us and does not block). */
  function purchasePanel(S, o = {}) {
    const r = S.recap; if (!r) return `<div class="callout">We'll add the details of your signed agreement here as soon as they're on file.</div>`;
    if (o.v2) return purchasePanelV2(S, o);
    const items = (r.line_items || []).map((x) => `<tr><td>${esc(x.name)}${x.qty && Number(x.qty) !== 1 ? ` <span class="muted">× ${esc(x.qty)}</span>` : ""}</td><td class="num">${money(x.line_total)}${x.billing === "monthly" ? "/mo" : ""}</td></tr>`).join("");
    const terms = (r.terms || []).map((g) => `<li>${esc(g)}</li>`).join("");
    const conf = r.confirmed || "";
    const ms = S.milestone || {};
    return `<div class="recap purchase-recap" id="recap"><p class="eyebrow">Your signed agreement</p>
      <h2>Please confirm what you purchased</h2>
      ${recapSummaryHtml(r)}
      ${items ? `<div class="tablewrap"><table class="sold-t"><thead><tr><th>Product / service</th><th class="num">Price</th></tr></thead><tbody>${items}</tbody></table></div>` : ""}
      ${terms ? `<div class="terms open-terms"><p class="eyebrow">Key terms</p><ul>${terms}</ul></div>` : ""}
      ${conf === "Y" ? `<div class="callout ok"><b>Confirmed</b> — this matches the agreement you signed${r.confirmed_at ? " on " + esc(String(r.confirmed_at).slice(0, 10)) : ""}.</div>` : ""}
      ${conf === "N" ? `<div class="callout"><b>Thanks — we'll take a look.</b> You can keep going. Tell us what to correct (it saves automatically).</div>
        <textarea id="recap-note" data-recapnote="1" maxlength="2000" placeholder="What should we correct?">${esc(o.note ?? r.correction ?? "")}</textarea>` : ""}
      ${conf !== "Y" ? `<label class="baa-agree purchase-agree"><input type="checkbox" id="purchase-agree" ${o.agree ? "checked" : ""}> <span>I confirm this is what we purchased in our signed agreement.</span></label>
        <div class="btn-row">
          <button class="btn btn-primary" type="button" id="purchase-confirm" ${o.agree ? "" : "disabled"}>Confirm purchase</button>
          <button class="btn btn-ghost" type="button" id="purchase-flag">Something looks wrong</button>
        </div>` : ""}
    </div>`;
  }

  /* Onboarding v2 step 1: the signed Qwilr agreement as a project narrative and scope of work (situation, goals,
     line items sold with qty > 0, payment terms), with Confirm or "Something's not right" (flags it to the AE and PM). */
  function purchasePanelV2(S, o = {}) {
    const r = S.recap;
    const sold = (r.line_items || []).filter((x) => x && String(x.name || "").trim() && (x.qty == null || x.qty === "" || Number(x.qty) > 0));
    const isMonthly = (x) => x.billing === "monthly" || x.billing_type === "recurring" || /per month|\/mo|monthly|collections/i.test(String(x.name || ""));
    const row = (x) => `<tr><td>${esc(x.name)}</td><td class="num">${x.qty && Number(x.qty) !== 1 ? esc(x.qty) : "1"}</td><td class="num">${money(x.line_total)}${isMonthly(x) ? "/mo" : ""}</td></tr>`;
    const once = sold.filter((x) => !isMonthly(x)), monthly = sold.filter(isMonthly);
    const bullets = Array.isArray(r.summary_bullets) ? r.summary_bullets.map((x) => String(x || "").trim()).filter(Boolean) : fallbackSentences(r.summary || "", 3);
    const goals = (r.goals || []).filter(Boolean), notes = (r.special_notes || []).filter(Boolean);
    const terms = (r.terms || []).filter(Boolean);
    const conf = r.confirmed || "";
    const facts = [["🚀", "Project start", r.start_date ? longDate(r.start_date) : "When this form is in"],
      ...(r.provider_count ? [["👩‍⚕️", "Providers", r.provider_count]] : []), ...(r.payer_count ? [["🏥", "Payers purchased", r.payer_count]] : []),
      ...(r.location ? [["📍", "Location", r.location]] : [])];
    const tbl = (rows, head) => rows.length ? `<h4>${head}</h4><div class="tablewrap"><table class="sold-t"><thead><tr><th>Item</th><th class="num">Qty</th><th class="num">Price</th></tr></thead><tbody>${rows.map(row).join("")}</tbody></table></div>` : "";
    return `<div class="recap purchase-recap v2" id="recap"><p class="eyebrow">Your signed agreement${r.proposal_name ? " · " + esc(r.proposal_name) : ""}</p>
      <h2>Does this match what you need?</h2>
      <div class="facts">${facts.map(([i, k, v]) => `<div class="fact"><span class="fi">${i}</span><div><small>${esc(k)}</small><b>${esc(v)}</b></div></div>`).join("")}</div>
      ${bullets.length ? `<h3>Your situation</h3><ul class="recap-bullets">${bullets.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>` : ""}
      ${goals.length ? `<h3>Your goals</h3><ul class="ticks">${goals.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>` : ""}
      ${notes.length ? `<h3>Things we'll keep in mind</h3><ul class="notes">${notes.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>` : ""}
      <h3>Scope of work</h3>
      ${tbl(once, "One-time project fees") + tbl(monthly, "Monthly fees (invoiced separately)") || '<p class="muted">Your team will add the line items from your agreement.</p>'}
      ${terms.length ? `<div class="terms open-terms"><p class="eyebrow">Payment terms</p><ul>${terms.map((g) => `<li>${esc(g)}</li>`).join("")}</ul></div>` : ""}
      ${conf === "Y" ? `<div class="callout ok"><b>Confirmed</b>. This matches the agreement you signed${r.confirmed_at ? " (confirmed " + esc(fmtDate(String(r.confirmed_at).slice(0, 10))) + ")" : ""}.</div>` : ""}
      ${conf === "N" ? `<div class="callout"><b>Thanks. We've let your Account Executive and project manager know.</b> Tell us what isn't right (it saves automatically). You can keep going while we look into it; your project is created once the purchase is confirmed.</div>
        <textarea id="recap-note" data-recapnote="1" maxlength="2000" placeholder="What isn't right?">${esc(o.note ?? r.correction ?? "")}</textarea>` : ""}
      ${conf !== "Y" ? `<label class="baa-agree purchase-agree"><input type="checkbox" id="purchase-agree" ${o.agree ? "checked" : ""}> <span>This matches what we purchased and what we need.</span></label>
        <div class="btn-row">
          <button class="btn btn-primary" type="button" id="purchase-confirm" ${o.agree ? "" : "disabled"}>Confirm purchase</button>
          <button class="btn btn-ghost" type="button" id="purchase-flag">Something's not right</button>
        </div>` : ""}
    </div>`;
  }

  /* Invoice & payment: first payment only (setup / initial installment per the signed Qwilr terms).
     Monthly maintenance, RCM fees and later installments are never shown here; those recurring fees are invoiced separately. */
  function paySection(S, o = {}) {
    const p = S.payments; if (!p) return "";
    if (p.billed_elsewhere) {
      return `<div class="paybox" id="pay"><p class="eyebrow">Invoice &amp; payment</p><h2>Your first invoice</h2>
        <p class="lead">Your invoice is in your <b>${p.billed_elsewhere === "cred" ? "Credentialing Kickoff" : "RCM Onboarding"}</b> form (same private-link email from your Continuant Healthcare Solutions team).</p></div>`;
    }
    const fp = p.first_payment;
    if (!fp) return "";
    const qp = (fp.quick_pay && fp.quick_pay.available) ? fp.quick_pay : (p.quick_pay && p.quick_pay.available ? p.quick_pay : null);
    const paid = fp.paid;
    const usedQp = (fp.paid_option === "quick_pay_full") || (qp && qp.used) || (p.quick_pay && p.quick_pay.used);
    const terms = fp.terms || [];
    const lineRows = (fp.lines || []).map((x) => `<tr><td><b>${esc(x.name)}</b>${x.qty && Number(x.qty) !== 1 ? `<div class="hint">Qty ${esc(x.qty)}${x.unit_price_cents != null ? " · " + cents(x.unit_price_cents) + " each" : ""}</div>` : ""}${x.note && x.note !== "Due now" ? `<div class="hint">${esc(x.note)}</div>` : ""}</td><td class="num">${esc(x.amount)}</td></tr>`).join("");
    const table = fp.lines && fp.lines.length ? `<div class="tablewrap"><table class="pay-t"><tbody>${lineRows}
        <tr class="pay-total"><td><b>Total due now</b></td><td class="num">${esc(paid ? (usedQp && p.quick_pay ? p.quick_pay.discounted : fp.due_now) : fp.due_now)}</td></tr>
      </tbody></table></div>` : "";
    let body;
    if (paid) {
      body = `<p class="lead"><b>Paid${fp.paid_at ? " " + esc(fmtDate(String(fp.paid_at).slice(0, 10))) : ""}${usedQp && (fp.quick_pay || p.quick_pay) ? ` with your ${(fp.quick_pay || p.quick_pay).percent}% quick-pay discount` : ""}. Thank you!</b></p>${table}`;
    } else if (fp.reason === "no_setup_due") {
      body = `<p class="lead">There is no setup or initial payment due on your signed agreement.</p>`;
    } else if (fp.ambiguous) {
      body = `<p class="lead">Your Continuant Healthcare Solutions team will confirm the first invoice from your signed agreement before it is sent.</p>`;
    } else if (!fp.available) {
      body = `<p class="lead">No first invoice is ready yet.</p>`;
    } else {
      const payBtn = p.stripe_enabled
        ? `<button class="btn btn-primary" type="button" data-invoice="first_payment">Pay ${esc(fp.due_now)} now</button>`
        : `<div class="callout invoice-soon"><b>Invoice will be sent.</b> Your Continuant Healthcare Solutions team will send this invoice to you. Nothing is due through this page yet.</div>`;
      const quick = qp && qp.available ? `<div class="pay-options">
          <div class="pay-opt best"><span class="pill ok">Save ${esc(qp.percent)}%</span><h3>Pay the project fee in full and save ${esc(qp.percent)}%</h3>
            <p class="big-amt">${esc(qp.discounted)} <s class="muted">${esc(qp.total)}</s></p>
            <p class="hint">Pay the full setup / project fee by <b>${esc(longDate(qp.deadline))}</b> (${esc(qp.business_days)} business days after signing) and save <b>${esc(qp.savings)}</b>.</p>
            ${p.stripe_enabled ? `<button class="btn btn-primary" type="button" data-invoice="quick_pay_full">Pay ${esc(qp.discounted)} now</button>` : `<p class="hint">To keep the discount, tell your Continuant Healthcare Solutions team you'd like to pay in full by ${esc(longDate(qp.deadline))}.</p>`}</div>
          <div class="pay-opt"><span class="pill">First invoice</span><h3>Pay the amount due now</h3>
            <p class="big-amt">${esc(fp.due_now)}</p>
            <p class="hint">${fp.percent && fp.percent < 100 ? `${esc(fp.percent)}% of the setup fee, as in your agreement.` : "The setup / initial payment in your agreement."}</p>
            ${p.stripe_enabled ? payBtn : ""}</div></div>` : "";
      body = `<p class="lead">Based on the agreement you signed.${qp && qp.available ? " You can pay the amount due now, or pay the full project fee within the quick-pay window and save." : " This invoice is the first payment only."}</p>
        ${quick}
        ${table}
        ${!(qp && qp.available) ? payBtn : (p.stripe_enabled ? "" : payBtn)}
        ${p.stripe_enabled ? `<p class="hint">🔒 Pay securely through the Stripe invoice in a new tab. We never see or store your card number.</p>` : ""}
        <div class="btn-row"><button class="btn btn-ghost" type="button" id="skip-payment">Skip payment for now</button></div>
        <p class="hint">Skip if you don't want the early-pay discount. Your Continuant Healthcare Solutions team will send the invoice later.</p>`;
    }
    return `<div class="paybox" id="pay"><p class="eyebrow">Invoice &amp; payment</p><h2>Your first invoice</h2>
      <p class="hint">This page is for one-time project fees only. Monthly maintenance and RCM fees, if any, are invoiced separately.</p>
      ${body}
      ${terms.length ? `<div class="terms open-terms"><p class="eyebrow">Payment terms for this invoice</p><ul>${terms.map((t) => `<li>${esc(t)}</li>`).join("")}</ul></div>` : ""}
    </div>`;
  }
  async function startPay(btn, api, toast) {
    btn.disabled = true;
    const w = window.open("", "_blank");
    try {
      const kind = btn.dataset.invoice;
      const path = kind ? "/invoice/create" : (btn.dataset.payfull ? "/pay-in-full/checkout" : `/payments/${encodeURIComponent(btn.dataset.pay)}/checkout`);
      const d = await api("POST", path, kind ? { kind } : {});
      if (w) w.location.href = d.url; else location.href = d.url;
      toast("The secure invoice opened in a new tab.");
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

  /* Primary practice address from an NPI Registry LOCATION record (never mailing).
     Called after the customer answers Yes to "Is this information correct?", so existing values are overwritten. */
  function formatNpiZip(zip) {
    const d = String(zip || "").replace(/\D/g, "");
    if (d.length >= 9) return d.slice(0, 5) + "-" + d.slice(5, 9);
    return d.slice(0, 5);
  }
  function applyNpiPracticeAddress(ctx, loc, opts = {}) {
    const filled = [];
    if (!loc || !String(loc.street1 || "").trim()) return filled;
    const locs = (ctx.get("locations") || []).slice();
    const l0 = locs[0] || {};
    const next = { ...l0, street1: loc.street1, street2: loc.street2 || "", city: loc.city || "", state: loc.state || "", zip: formatNpiZip(loc.zip || "") };
    if (opts.npi && !next.group_npi) next.group_npi = opts.npi;
    if (opts.nameIfBlank && !String(next.name || "").trim()) next.name = String(opts.nameIfBlank).trim();
    locs[0] = next;
    ctx.set("locations", locs);
    if (opts.countPath && !ctx.get(opts.countPath)) ctx.set(opts.countPath, opts.countValue || "1");
    filled.push(opts.addressLabel || "practice address");
    if (opts.phonePath && loc.phone) { ctx.set(opts.phonePath, loc.phone); filled.push("phone"); }
    if (opts.faxPath && loc.fax && !ctx.get(opts.faxPath)) { ctx.set(opts.faxPath, loc.fax); filled.push("fax"); }
    return filled;
  }
  /* Backfill Primary practice location from a confirmed (Yes) or corrected (No) NPI review.
     Only fills blank fields so later customer edits are never overwritten. */
  function syncPrimaryLocationFromNpiReview(ctx, opts = {}) {
    const r = ctx.get("npi_review.group") || {};
    if (r.correct !== "Y" && r.correct !== "N") return false;
    const src = r.correct === "Y" ? (r.found || {}) : (r.entered || {});
    const locs = (ctx.get("locations") || []).slice();
    const next = { ...(locs[0] || {}) };
    let changed = false;
    const put = (k, v) => {
      const val = k === "zip" ? formatNpiZip(v || "") : String(v == null ? "" : v).trim();
      if (!val || String(next[k] || "").trim()) return;
      next[k] = val; changed = true;
    };
    put("street1", src.street1);
    put("street2", src.street2);
    put("city", src.city);
    put("state", src.state);
    put("zip", src.zip);
    put("name", opts.practiceName || src.name || "");
    if (opts.npi) put("group_npi", opts.npi);
    if (changed) { locs[0] = next; ctx.set("locations", locs); }
    if (opts.countPath && !ctx.get(opts.countPath) && (next.street1 || next.zip || src.street1 || src.zip)) {
      ctx.set(opts.countPath, opts.countValue || "1");
      changed = true;
    }
    return changed;
  }
  async function fillCountyFromZip(ctx, prefix) {
    prefix = prefix || "locations.0";
    const cP = ctx.countyPath && ctx.countyPath(prefix);
    if (!cP || String(ctx.get(cP) || "").trim()) return false;
    const z = String(ctx.get(prefix + ".zip") || "").replace(/\D/g, "").slice(0, 5);
    if (z.length !== 5) return false;
    try {
      const d = await ctx.api("GET", "/zip/" + z);
      if (d && d.result === "found" && d.county) { ctx.set(cP, d.county); return true; }
    } catch (e) {}
    return false;
  }
  async function checkFilledAddress(ctx, prefix) {
    const btn = document.querySelector(`[data-verify="${CSS.escape(prefix || "locations.0")}"]`);
    if (btn) await verifyAddress(ctx, btn);
  }

  function titleOrgName(name) {
    return String(name || "").replace(/\b\w+/g, (w) => /^(LLC|PLLC|PC|PA|INC|LLP|MD|DO|NP|PT)$/i.test(w) ? w.toUpperCase() : (w.charAt(0).toUpperCase() + w.slice(1).toLowerCase()));
  }
  function snapshotNpiFound(d) {
    const loc = d.location || {};
    const code = d.taxonomy_code || ((d.taxonomy || "").split(/\s+/)[0] || "");
    return {
      name: d.organization_name || d.name || [d.first, d.last].filter(Boolean).join(" "),
      taxonomy: d.taxonomy || "", taxonomy_desc: d.taxonomy_desc || "", taxonomy_code: code,
      first: d.first || "", last: d.last || "", credential: d.credential || "",
      street1: loc.street1 || "", street2: loc.street2 || "", city: loc.city || "", state: loc.state || "",
      zip: formatNpiZip(loc.zip || ""), phone: loc.phone || "", fax: loc.fax || "",
      enumeration_type: d.enumeration_type || "", license_state: d.license_state || "", license_number: d.license_number || "",
    };
  }
  function fmtFoundLine(f) {
    const addr = [f.street1, f.street2, [f.city, f.state, f.zip].filter(Boolean).join(" ")].filter(Boolean).join(", ");
    return { name: f.name || [f.first, f.last].filter(Boolean).join(" "), taxonomy: f.taxonomy || f.taxonomy_desc || "", address: addr, phone: f.phone || "", credential: f.credential || "" };
  }
  function formatNpiReviewSummary(review) {
    if (!review || !review.found) return "";
    const f = fmtFoundLine(review.found), ent = review.entered || {};
    if (review.correct === "Y") return "Yes — matches the NPI Registry: " + [f.name, f.address, f.phone].filter(Boolean).join(" · ");
    if (review.correct === "N") {
      const entered = [ent.name || [ent.first, ent.last].filter(Boolean).join(" "), ent.street1, ent.city, ent.state, ent.zip, ent.phone].filter(Boolean).join(", ");
      return "No — does not match the NPI Registry (" + [f.name, f.address].filter(Boolean).join(" · ") + ")."
        + (entered ? " Entered: " + entered + "." : "") + (review.note ? " Note: " + review.note : "");
    }
    return "Not yet confirmed";
  }
  function npiReviewPanel(review, opts = {}) {
    const r = review || {}, current = String(opts.currentNpi || "").replace(/\D/g, "");
    if (!r.found || String(r.npi || "") !== current || current.length !== 10) return "";
    const f = fmtFoundLine(r.found), key = opts.key, kind = opts.kind || "group";
    const rows = [["Name", f.name], kind === "provider" && f.credential ? ["Credentials", f.credential] : null,
      ["Taxonomy", f.taxonomy], f.address ? ["Practice address", f.address] : null, f.phone ? ["Phone", f.phone] : null].filter(Boolean);
    const yn = [["Y", "Yes"], ["N", "No"]].map(([v, lab]) => `<button type="button" class="chip" role="radio" data-npicorrect="${esc(key)}" data-val="${v}" aria-pressed="${r.correct === v}">${lab}</button>`).join("");
    let extra = "";
    if (r.correct === "Y") extra = `<p class="hint">We'll use this ${kind === "group" ? "practice name, address and phone" : "name and specialty"} on the form.</p>`;
    if (r.correct === "N") {
      const ent = r.entered || {}, st = opts.states || [];
      const inp = (suffix, label, val, o = {}) => {
        const path = `${opts.reviewPath}.entered.${suffix}`;
        const mir = (opts.mirrors && opts.mirrors[suffix]) ? ` data-npi-mirror="${esc(opts.mirrors[suffix])}"` : "";
        return `<div class="field tight"><label for="nr-${esc(key)}-${suffix}">${label}</label><input id="nr-${esc(key)}-${suffix}" data-path="${esc(path)}"${mir} type="${o.type || "text"}" value="${esc(val || "")}" ${o.max ? `maxlength="${o.max}"` : ""} ${o.im ? `inputmode="${o.im}"` : ""} autocomplete="off"></div>`;
      };
      const fields = kind === "group"
        ? `${inp("name", "Correct practice name", ent.name)}
            <div class="row-3">${inp("zip", "ZIP", ent.zip, { im: "numeric", max: 10 })}${inp("city", "City", ent.city)}${`<div class="field tight"><label for="nr-${esc(key)}-state">State</label><select id="nr-${esc(key)}-state" data-path="${esc(opts.reviewPath + ".entered.state")}"${opts.mirrors && opts.mirrors.state ? ` data-npi-mirror="${esc(opts.mirrors.state)}"` : ""}><option value="">Choose…</option>${st.map((s) => `<option ${s === (ent.state || "") ? "selected" : ""}>${esc(s)}</option>`).join("")}</select></div>`}</div>
            ${inp("street1", "Street address", ent.street1)}${inp("street2", "Suite / unit", ent.street2)}
            ${inp("phone", "Phone", ent.phone, { type: "tel" })}`
        : `${opts.mirrors && opts.mirrors.first ? `<div class="row-2">${inp("first", "Correct first name", ent.first)}${inp("last", "Correct last name", ent.last)}</div>` : inp("name", "Correct name", ent.name)}
            ${inp("phone", "Phone", ent.phone, { type: "tel" })}`;
      extra = `<div class="npi-entered"><p>Please enter the correct information. Your Continuant Healthcare Solutions team will see how it differs from the registry.</p>
        ${fields}
        <div class="field"><label for="nr-${esc(key)}-note">What's different? <span class="muted">(optional)</span></label>
          <textarea id="nr-${esc(key)}-note" data-path="${esc(opts.reviewPath)}.note" maxlength="1000" placeholder="Anything we should know about the difference">${esc(r.note || "")}</textarea></div>
        <div class="err" data-err="${esc(opts.reviewPath)}.entered"></div></div>`;
    }
    return `<div class="npi-review" data-field="${esc(opts.reviewPath)}.correct">
      <p class="npi-found-label">NPI Registry result</p>
      <ul class="npi-found">${rows.map(([k, v]) => `<li><span class="muted">${esc(k)}</span> <b>${esc(v)}</b></li>`).join("")}</ul>
      <p class="npi-q">Is this information correct? <span class="req" aria-hidden="true">*</span></p>
      <div class="chips small" role="radiogroup" aria-label="Is this information correct?">${yn}</div>
      <div class="err" data-err="${esc(opts.reviewPath)}.correct"></div>
      ${extra}
    </div>`;
  }

  window.KickoffUI = { locationChoicesPanel,  esc, money, cents, longDate, fmtDate, paintProgress, recapPanel, purchasePanel, paySection, startPay, zipAutofill, verifyAddress, useAddress, matchedRecordsPanel, formatNpiZip, applyNpiPracticeAddress, syncPrimaryLocationFromNpiReview, fillCountyFromZip, checkFilledAddress, titleOrgName, snapshotNpiFound, formatNpiReviewSummary, npiReviewPanel };
})();
