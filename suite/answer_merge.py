"""Deep-merge for wizard answer payloads.

A missing key is left unchanged. A key that is present (including an empty string
or an empty list) is an explicit write. An empty payload is a no-op.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

LARGE_CLEAR_LIMIT = 20
# Keyed collections the wizard always sends whole (the customer's current selection). A present value replaces the stored
# one, so un-checking a payer is saved; a key that is absent is still left unchanged (merge-only everywhere else).
REPLACE_PATHS = {("payers", "selected")}


def merge_answers(current: dict, patch: Any) -> dict:
    """Return a new answers dict: `current` updated by `patch`. Lists and scalars
    in the patch replace the value at that key; nested dicts are merged key-by-key (except REPLACE_PATHS)."""
    if not isinstance(patch, dict) or not patch:
        return deepcopy(current if isinstance(current, dict) else {})
    return _merge(current if isinstance(current, dict) else {}, patch)


def _merge(cur: dict, patch: dict, path: tuple = ()) -> dict:
    out = deepcopy(cur)
    for k, v in patch.items():
        if k in cur and isinstance(cur[k], dict) and isinstance(v, dict) and path + (k,) not in REPLACE_PATHS:
            out[k] = _merge(cur[k], v, path + (k,))
        else:
            out[k] = deepcopy(v)
    return out


def nonempty_leaves(o: Any, pre: str = "") -> dict[str, str]:
    """Non-empty leaf values by path (list rows by index; uid keys skipped)."""
    out: dict[str, str] = {}
    if isinstance(o, dict):
        for k, v in o.items():
            if k != "uid":
                out.update(nonempty_leaves(v, f"{pre}.{k}" if pre else str(k)))
    elif isinstance(o, list):
        for i, v in enumerate(o):
            out.update(nonempty_leaves(v, f"{pre}.{i}"))
    elif o not in (None, "", False, "false") and str(o).strip():
        out[pre] = str(o).strip()
    return out


def removed_leaves(before: dict, after: dict) -> list[str]:
    """Paths that had a non-empty value before and are missing or empty after."""
    old, new = nonempty_leaves(before), nonempty_leaves(after)
    return sorted(k for k in old if k not in new)
