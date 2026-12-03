/* Shared "Recap & payments" admin tab for both onboarding admins (/cred/admin and /rcm/admin).
   KickoffAdmin.tab(billing) renders it; KickoffAdmin.click(button, ctx) handles its buttons (returns true when handled). */
(() => {
  "use strict";
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const md = (iso) => { if (!iso) return "—"; const [y, m, d] = iso.slice(0, 10).split("-"); return `${m}-${d}-${y}`; };
  const local = (iso) => iso ? new Date(iso).toLocaleString("en-US", { timeZone: "America/Los_Angeles", dateStyle: "medium", timeStyle: "short" }) + " PT" : "—";
  const kv = (rows) => `<dl class="kv">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v || "—")}</dd>`).join("")}</dl>`;
  const usd = (v) => v == null ? "—" : "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: Number(v) % 1 ? 2 : 0, maximumFractionDigits: 2 });
  const cents = (c) => c == null ? "—" : usd(c / 100);
  const APPN = { cred: "Credentialing Kickoff", rcm: "RCM Onboarding" };

  function tab(b) {
    const r = b.recap, pays = b.payments || [], bill = b.billing || {}, qp = b.quick_pay;
    const stripe = !b.stripe_invoices_enabled ? '<span class="pill warn">Stripe invoices not enabled: customers see "Invoice will be sent"</span>'
      : `<span class="pill ok">Stripe ${esc(b.stripe_mode)} mode (invoices on)</span>${b.webhook_configured ? "" : ' <span class="pill bad">webhook secret missing</span>'}`;
    if (!r) return `<p class="muted">No signed Qwilr proposal recap has been pushed for this form yet (box: <code>pending_cw_onboarding.py --push-recap</code>).</p><p>${stripe}</p>`;
    const elsewhere = r.billing_home && r.billing_home !== b.app;
    const st = { due: "bad", scheduled: "warn", paid: "ok", active: "ok", waiting: "", cancelled: "" };
    let h = `<div class="recap-admin"><div class="toolbar"><h3 class="grow">Signed proposal recap ${r.published ? '<span class="pill ok">visible to customer</span>' : '<span class="pill warn">admin preview only: not shown to the customer</span>'}</h3>
      <span class="spacer"></span>${r.published ? '<button class="btn btn-ghost btn-small" data-kact="unpublish" type="button">Hide from customer</button>' : '<button class="btn btn-teal btn-small" data-kact="publish" type="button">Publish to customer</button>'}</div>
      <p>${stripe} ${r.accepted ? `<span class="pill ok">Qwilr accepted ${md(r.accepted_at)}</span>` : '<span class="pill warn">Qwilr page not marked accepted</span>'}</p>
      ${kv([["Proposal", r.proposal_name], ["Deal", `${r.deal_id || "—"}${r.hubspot_deal_id ? " · HubSpot " + r.hubspot_deal_id : ""}`], ["Executive summary", ((r.summary_bullets || []).filter(Boolean).join("\n") || r.summary)], ["Goals", (r.goals || []).join("\n")],
        ["Special notes", (r.special_notes || []).join("\n")], ["Start date", md(r.start_date)], ["Providers", r.provider_count ? r.provider_count + (r.provider_count_source === "hubspot" ? " (from HubSpot)" : "") : ""], ["Purchased payers", r.payer_count != null ? r.payer_count + (r.payer_count_source === "qwilr_lines" ? " (from Qwilr line items)" : "") : ""], ["Payer count source lines", (r.payer_count_lines || []).map((x) => `${x.name} → ${x.payers} (${x.role})`).join("\n")], ["Location", r.location],
        ["Sold (qty > 0)", (r.line_items || []).map((x) => `${x.name} × ${x.qty}: ${usd(x.line_total)}${x.billing === "monthly" ? "/mo" : ""}`).join("\n")],
        ["One-time / monthly", `${usd(r.one_time_total)} one-time · ${usd(r.recurring_monthly)}/month`], ["Payment terms", (r.terms || []).join(" · ")],
        ["Billed in", APPN[r.billing_home] || r.billing_home],
        ["Customer: did we get this right?", r.customer_confirmed ? (r.customer_confirmed === "Y" ? "Yes" : "Not quite: " + (r.customer_correction || "")) + ` (${local(r.confirmed_at)})` : "Not answered yet"],
        ["Pushed", `${local(r.pushed_at)} · ${r.source || ""}`]])}</div>`;
    if (r.payer_count_flag) h += `<div class="callout">${r.payer_count != null ? "" : '<span class="pill warn">Payer count not determined</span> '}${esc(r.payer_count_flag)}</div>`;
    if (elsewhere) return h + `<div class="callout">This deal is billed in the <b>${esc(APPN[r.billing_home] || r.billing_home)}</b> form (one agreement, one invoice). The customer's form here shows the recap and points them there to pay.</div>`;
    h += `<div class="toolbar mt"><h3 class="grow">Payment option chosen: <span class="pill ${bill.payment_option ? "ok" : ""}">${esc(bill.payment_option_label || "Not chosen yet")}</span></h3></div>`;
    const fp = b.first_payment;
    if (fp) {
      const flines = (fp.lines || []).map((x) => `${x.name}: ${x.amount}`).join(" · ");
      h += `<div class="callout"><b>Customer first invoice</b> (setup / initial payment only; monthly and RCM fees are invoiced separately and hidden from the customer, along with later installments):
        ${fp.ambiguous ? '<span class="pill bad">Terms need review — amount was not guessed</span> ' : ""}
        ${fp.reason === "no_setup_due" ? "No setup or initial payment due." : `Due now <b>${esc(fp.due_now)}</b> of setup ${esc(fp.setup)}${fp.percent && fp.percent < 100 ? " (" + esc(fp.percent) + "% up front)" : ""}.`}
        ${flines ? `<div class="rule">${esc(flines)}</div>` : ""}
        ${fp.paid ? `<span class="pill ok">Paid ${md(fp.paid_at)}</span>` : ""}
        ${bill.first_invoice_id ? `<span class="pill">Stripe invoice created</span>` : ""}</div>`;
    }
    if (qp) {
      h += `<div class="callout"><b>Quick-pay discount</b> (from the terms): ${esc(qp.percent)}% off the one-time balance when paid in full within ${esc(qp.business_days)} business days of signing.
        Regular ${cents(qp.total_cents)} → <b>${cents(qp.discounted_cents)}</b> (saves ${cents(qp.savings_cents)}). Deadline <b>${md(qp.deadline)}</b> (counted from ${md(qp.anchor)}${r.accepted_at ? ", the signing date" : ", the start date: the Qwilr page isn't marked accepted yet"}; weekends and federal holidays skipped).
        ${qp.used ? `<span class="pill ok">Used: paid ${cents(qp.paid_cents)}</span>` : qp.available ? '<span class="pill ok">Offered to the customer now</span> <button class="btn btn-ghost btn-small" data-kact="qpaid" type="button">Record pay-in-full (offline)</button>' : `<span class="pill">Not offered${qp.blocked_reason ? ": " + esc(qp.blocked_reason) : ": deadline passed"}</span>`}</div>`;
    }
    h += `<div class="toolbar mt"><h3 class="grow">Payment schedule</h3><span class="spacer"></span>
      ${bill.project_completed_at ? `<span class="pill ok">Project complete ${md(bill.project_completed_at)}</span><button class="btn btn-ghost btn-small" data-kact="uncomplete" type="button">Undo complete</button>`
        : '<button class="btn btn-teal btn-small" data-kact="complete" type="button">Mark project complete</button>'}
      <button class="btn btn-ghost btn-small" data-kact="rebuild" type="button">Rebuild from Qwilr terms</button></div>`;
    h += pays.length ? `<div class="tablewrap"><table class="tasks"><thead><tr><th>#</th><th>Installment</th><th>Amount</th><th>Due</th><th>Status</th><th>Paid</th><th>Stripe</th><th></th></tr></thead><tbody>${pays.map((p) => `
      <tr><td>${p.seq}</td><td>${esc(p.label)}<div class="rule">${esc(p.due_rule || "")}${p.note ? " · " + esc(p.note) : ""}</div></td><td>${esc(p.amount)}${p.kind === "maintenance" ? "/mo" : ""}${p.paid_cents != null && p.paid_cents !== p.amount_cents ? `<div class="rule">paid ${cents(p.paid_cents)}</div>` : ""}</td>
      <td>${p.due_date ? md(p.due_date) : esc(p.due_label || "")}</td><td><span class="pill ${st[p.status] || ""}">${esc(p.status)}</span>${p.invoiced_separately ? ' <span class="pill">invoiced separately</span>' : ""}</td><td>${p.paid_at ? local(p.paid_at) + " · " + esc(p.paid_via || "") + (p.paid_option === "quick_pay_full" ? " · quick-pay" : "") : "—"}</td>
      <td class="rule">${esc(p.invoiced_separately ? "invoiced separately (not Stripe)" : (p.stripe_subscription_id || p.stripe_payment_intent || (p.stripe_session_id ? "checkout started" : "")))}</td>
      <td>${["paid", "active"].includes(p.status) ? (p.paid_via === "offline" ? `<button class="btn-link" data-kunpaid="${p.id}" type="button">Undo</button>` : "") : `<button class="btn btn-ghost btn-small" data-kmarkpaid="${p.id}" type="button">Mark paid (offline)</button>`}</td></tr>`).join("")}</tbody></table></div>` : '<p class="muted">No installments.</p>';
    if ((r.schedule_notes || []).length) h += `<div class="callout"><b>Schedule notes</b><ul>${r.schedule_notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul></div>`;
    h += `<p class="hint">Stripe charges only one-time project fees (the first invoice, later one-time installments, and the quick-pay discount). Monthly maintenance and RCM fees stay on this schedule as invoiced separately and are never charged through Stripe. The customer page shows the first payment only.</p>`;
    return h;
  }

  /* ctx: {api, base: "/cred" | "/rcm", id, done(billing) -> re-render} */
  async function click(t, ctx) {
    const A = `${ctx.base}/api/admin/submissions/${ctx.id}`;
    if (t.dataset.kmarkpaid) { const note = prompt("Record an offline payment (check / ACH outside Stripe). Optional note:", ""); if (note === null) return true; ctx.done(await ctx.api("POST", `${ctx.base}/api/admin/payments/${t.dataset.kmarkpaid}/mark-paid`, { note })); return true; }
    if (t.dataset.kunpaid) { if (!confirm("Undo this offline payment record?")) return true; ctx.done(await ctx.api("POST", `${ctx.base}/api/admin/payments/${t.dataset.kunpaid}/mark-paid`, { undo: true })); return true; }
    switch (t.dataset.kact) {
      case "publish": if (!confirm("Show the proposal recap and payment schedule to the customer in their form?")) return true; ctx.done(await ctx.api("POST", `${A}/recap/publish`, { published: true })); return true;
      case "unpublish": ctx.done(await ctx.api("POST", `${A}/recap/publish`, { published: false })); return true;
      case "rebuild": if (!confirm("Rebuild the unpaid installments from the Qwilr terms? Paid installments are kept.")) return true; ctx.done(await ctx.api("POST", `${A}/schedule/rebuild`)); return true;
      case "complete": { if (!confirm("Mark the initial project complete? Monthly maintenance and RCM fees, if any, will be marked due on this schedule as invoiced separately — they are not charged through Stripe.")) return true; const r = await ctx.api("POST", `${A}/project-complete`, {}); alert(r.result || "Done"); ctx.done(r); return true; }
      case "uncomplete": if (!confirm("Undo project complete?")) return true; ctx.done(await ctx.api("POST", `${A}/project-complete`, { undo: true })); return true;
      case "qpaid": { const note = prompt("Record that the customer paid the whole one-time balance at the quick-pay discount outside Stripe. Optional note:", ""); if (note === null) return true; ctx.done(await ctx.api("POST", `${A}/quick-pay/mark-paid`, { note })); return true; }
      default: return false;
    }
  }
  window.KickoffAdmin = { tab, click };
})();
