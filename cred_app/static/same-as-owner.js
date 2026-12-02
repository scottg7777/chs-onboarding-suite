/* Pure helpers for "Same as Owner" on billing contact cards. Loaded before wizard.js. */
(function (root) {
  "use strict";
  function splitFullName(name) {
    const t = String(name || "").trim().replace(/\s+/g, " ");
    if (!t) return { first: "", last: "" };
    const i = t.indexOf(" ");
    return i < 0 ? { first: t, last: "" } : { first: t.slice(0, i), last: t.slice(i + 1) };
  }
  function namesMatch(a, b) {
    const n = (s) => String(s || "").trim().toLowerCase().replace(/\s+/g, " ");
    return !!(n(a) && n(a) === n(b));
  }
  function ownerBillingFields(owner, contact) {
    const { first, last } = splitFullName(owner && owner.name);
    const out = { first, last, email: "", phone: "" };
    const c = contact || {};
    const full = `${first} ${last}`.trim();
    if (namesMatch(c.name, (owner && owner.name) || "") || namesMatch(c.name, full)) {
      out.email = String(c.email || "").trim();
      out.phone = String(c.phone || "").trim();
    }
    return out;
  }
  function hasCopyableFields(fields) {
    return !!(fields && (fields.first || fields.last || fields.email || fields.phone));
  }
  root.SameAsOwner = { splitFullName, namesMatch, ownerBillingFields, hasCopyableFields };
})(typeof window !== "undefined" ? window : globalThis);
