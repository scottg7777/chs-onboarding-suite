/* Copy one weekday's office hours to Monday–Friday (never Saturday or Sunday). Loaded before wizard.js. */
(function (root) {
  "use strict";
  const WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"];
  const WEEKEND = ["sat", "sun"];
  function dayHours(hours, day) {
    const h = (hours && hours[day]) || {};
    if (h.closed) return { open: "", close: "", closed: true };
    return { open: String(h.open || ""), close: String(h.close || ""), closed: false };
  }
  function canCopy(src) {
    return !!(src && (src.closed || String(src.open || "").trim() || String(src.close || "").trim()));
  }
  function copyWeekdays(hours, fromDay) {
    const src = dayHours(hours, fromDay);
    const prev = {};
    WEEKDAYS.forEach((d) => { prev[d] = dayHours(hours, d); });
    if (!WEEKDAYS.includes(fromDay) || !canCopy(src)) return { ok: false, hours: hours || {}, prev, copied: 0 };
    const next = Object.assign({}, hours || {});
    WEEKDAYS.forEach((d) => { next[d] = { open: src.open, close: src.close, closed: src.closed }; });
    WEEKEND.forEach((d) => { if ((hours || {})[d] != null) next[d] = hours[d]; });
    return { ok: true, hours: next, prev, copied: WEEKDAYS.length };
  }
  function applyUndo(hours, prev) {
    const next = Object.assign({}, hours || {});
    WEEKDAYS.forEach((d) => { if (prev && prev[d]) next[d] = { open: prev[d].open, close: prev[d].close, closed: !!prev[d].closed }; });
    return next;
  }
  root.CopyWeekdays = { WEEKDAYS, WEEKEND, dayHours, canCopy, copyWeekdays, applyUndo };
})(typeof window !== "undefined" ? window : globalThis);
