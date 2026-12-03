"""Free public lookups used by the Credentialing Kickoff form (server-side, so the page CSP stays connect-src 'self').

  zip_lookup(zip)          ZIP -> city, state (+ county)   api.zippopotam.us (free, no key) + FCC Area API for county
  verify_address(...)      address standardization + county:
                             USPS Addresses API v3 when USPS_CLIENT_ID / USPS_CLIENT_SECRET are set (optional, OAuth),
                             else the free US Census Bureau geocoder (no key)
  npi_search(...)          NPPES NPI Registry search by name + state (free, no key)
Results are cached in memory; no form data other than the address / ZIP / name being looked up leaves the server,
and nothing is logged.
"""
from __future__ import annotations

import os
import re
import time
from typing import Any

import httpx

_cache: dict[str, tuple[float, Any]] = {}
TTL = 24 * 3600
UA = {"User-Agent": "CHS-Onboarding/1.0 (+https://www.continuant.com)"}


_DIRS = {"N", "S", "E", "W", "NE", "NW", "SE", "SW", "PO", "US", "FM", "SR", "CR"}


def format_npi_zip(postal: str) -> str:
    """NPPES postal_code is 5 or 9 digits (often unhyphenated). Keep ZIP+4 when present; otherwise 5 digits."""
    digits = re.sub(r"\D", "", postal or "")
    if len(digits) >= 9:
        return f"{digits[:5]}-{digits[5:9]}"
    return digits[:5]


def tc(v: str) -> str:
    """Title-case an address line, keeping directionals upper case and ordinals lower case (1st, 22nd)."""
    out = []
    for w in str(v or "").split():
        u = w.upper().strip(",.")
        if u in _DIRS:
            out.append(w.upper())
        elif re.fullmatch(r"\d+(ST|ND|RD|TH)", u):
            out.append(w.lower())
        else:
            out.append(w[:1].upper() + w[1:].lower())
    return " ".join(out)


def _cached(key: str):
    v = _cache.get(key)
    if v and time.time() - v[0] < TTL:
        return v[1]
    return None


def _put(key: str, val: Any) -> Any:
    if len(_cache) > 5000:
        _cache.clear()
    _cache[key] = (time.time(), val)
    return val


def _county_fcc(client: httpx.Client, lat: str | float, lon: str | float) -> str:
    try:
        r = client.get("https://geo.fcc.gov/api/census/area", params={"lat": lat, "lon": lon, "format": "json"}, timeout=8)
        res = (r.json().get("results") or [])
        name = (res[0].get("county_name") or "") if res else ""
        return re.sub(r"\s+(County|Parish|Borough|Census Area|Municipality)$", "", name)
    except Exception:  # noqa: BLE001
        return ""


def zip_lookup(z: str) -> dict:
    z = re.sub(r"\D", "", z or "")[:5]
    if len(z) != 5:
        return {"result": "invalid"}
    hit = _cached("zip:" + z)
    if hit:
        return hit
    try:
        with httpx.Client(timeout=8, headers=UA) as c:
            r = c.get(f"https://api.zippopotam.us/us/{z}")
            if r.status_code == 404:
                return _put("zip:" + z, {"result": "not_found", "zip": z})
            d = r.json()
            places = d.get("places") or []
            if not places:
                return _put("zip:" + z, {"result": "not_found", "zip": z})
            p = places[0]
            county = _county_fcc(c, p.get("latitude"), p.get("longitude"))
            out = {"result": "found", "zip": z, "city": (p.get("place name") or "").title(), "state": p.get("state abbreviation") or "",
                   "county": county, "cities": sorted({(x.get("place name") or "").title() for x in places})[:10], "source": "zippopotam.us"}
            return _put("zip:" + z, out)
    except Exception:  # noqa: BLE001
        return {"result": "error", "zip": z}


# --------------------------------------------------------------------------- address verification
_usps_token: dict[str, Any] = {}


def _usps_creds() -> tuple[str, str]:
    return (os.environ.get("USPS_CLIENT_ID") or "").strip(), (os.environ.get("USPS_CLIENT_SECRET") or "").strip()


def usps_enabled() -> bool:
    a, b = _usps_creds()
    return bool(a and b)


def _usps(street1: str, street2: str, city: str, state: str, z: str) -> dict | None:
    cid, sec = _usps_creds()
    if not (cid and sec):
        return None
    try:
        with httpx.Client(timeout=10, headers=UA) as c:
            if not _usps_token.get("tok") or _usps_token.get("exp", 0) < time.time() + 60:
                t = c.post("https://apis.usps.com/oauth2/v3/token", json={"grant_type": "client_credentials", "client_id": cid, "client_secret": sec})
                if t.status_code != 200:
                    return None
                tj = t.json()
                _usps_token.update(tok=tj.get("access_token"), exp=time.time() + int(tj.get("expires_in") or 3000))
            params = {"streetAddress": street1, "state": state}
            if street2:
                params["secondaryAddress"] = street2
            if city:
                params["city"] = city
            if z:
                params["ZIPCode"] = z[:5]
            r = c.get("https://apis.usps.com/addresses/v3/address", params=params, headers={"Authorization": f"Bearer {_usps_token['tok']}"})
            if r.status_code == 404 or r.status_code == 400:
                return {"result": "not_found", "source": "USPS"}
            if r.status_code != 200:
                return None
            a = r.json().get("address") or {}
            zp = a.get("ZIPCode") or ""
            return {"result": "found", "source": "USPS", "street1": tc(a.get("streetAddress") or ""), "street2": a.get("secondaryAddress") or "",
                    "city": (a.get("city") or "").title(), "state": a.get("state") or "", "zip": zp + (f"-{a['ZIPPlus4']}" if a.get("ZIPPlus4") else ""),
                    "county": ""}
    except Exception:  # noqa: BLE001
        return None


def _census(street1: str, city: str, state: str, z: str) -> dict:
    one = ", ".join(x for x in (street1, city, f"{state} {z}".strip()) if x)
    try:
        with httpx.Client(timeout=12, headers=UA) as c:
            r = c.get("https://geocoding.geo.census.gov/geocoder/geographies/onelineaddress",
                      params={"address": one, "benchmark": "Public_AR_Current", "vintage": "Current_Current", "layers": "Counties", "format": "json"})
            ms = ((r.json().get("result") or {}).get("addressMatches") or [])
            if not ms:
                return {"result": "not_found", "source": "US Census geocoder"}
            m = ms[0]
            ac = m.get("addressComponents") or {}
            parts = [ac.get("preQualifier"), ac.get("preDirection"), ac.get("preType"), ac.get("streetName"), ac.get("suffixType"),
                     ac.get("suffixDirection"), ac.get("suffixQualifier")]
            street = " ".join(p for p in parts if p)
            matched = m.get("matchedAddress") or ""
            num = matched.split(" ", 1)[0] if matched and matched[0].isdigit() else ""
            cnty = ((m.get("geographies") or {}).get("Counties") or [{}])[0].get("BASENAME") or ""
            return {"result": "found", "source": "US Census geocoder", "street1": tc(f"{num} {street}".strip()), "street2": "",
                    "city": (ac.get("city") or "").title(), "state": ac.get("state") or "", "zip": ac.get("zip") or "",
                    "county": cnty, "matched": tc(matched)}
    except Exception:  # noqa: BLE001
        return {"result": "error", "source": "US Census geocoder"}


def verify_address(street1: str, street2: str, city: str, state: str, z: str) -> dict:
    street1, street2, city, state, z = (str(x or "").strip()[:120] for x in (street1, street2, city, state, z))
    if len(street1) < 4 or not (z or (city and state)):
        return {"result": "invalid"}
    key = "addr:" + "|".join((street1, street2, city, state, z)).lower()
    hit = _cached(key)
    if hit:
        return hit
    out = _usps(street1, street2, city, state, z)
    census = None
    if out is None or out.get("result") != "found":
        census = _census(street1, city, state, z)
        out = census if (out is None or census.get("result") == "found") else out
    elif not out.get("county"):
        census = _census(out["street1"], out["city"], out["state"], out["zip"][:5])
        out["county"] = census.get("county", "") if census.get("result") == "found" else ""
    if out.get("result") == "found" and street2 and not out.get("street2"):
        out["street2"] = street2
    if out.get("result") == "found" and not out.get("county") and out.get("zip"):
        out["county"] = (zip_lookup(out["zip"][:5]) or {}).get("county", "")
    return _put(key, out) if out.get("result") in ("found", "not_found") else out


# --------------------------------------------------------------------------- NPI search (NPPES)
def npi_search(first: str, last: str, state: str, org: str = "") -> dict:
    first, last, state, org = (re.sub(r"[^A-Za-z .'\-&]", "", str(x or ""))[:60].strip() for x in (first, last, state, org))
    if not ((last and len(last) >= 2) or (org and len(org) >= 3)):
        return {"result": "invalid", "results": []}
    params: dict[str, str] = {"version": "2.1", "limit": "10"}
    if org:
        params.update(enumeration_type="NPI-2", organization_name=org + ("*" if len(org) >= 3 else ""))
    else:
        params.update(enumeration_type="NPI-1", last_name=last)
        if first:
            params["first_name"] = first + "*" if len(first) >= 2 else first
    if len(state) == 2:
        params["state"] = state.upper()
    key = "npis:" + "|".join(f"{k}={v}" for k, v in sorted(params.items())).lower()
    hit = _cached(key)
    if hit:
        return hit
    try:
        with httpx.Client(timeout=10, headers=UA) as c:
            res = c.get("https://npiregistry.cms.hhs.gov/api/", params=params).json().get("results") or []
    except Exception:  # noqa: BLE001
        return {"result": "error", "results": []}
    out = []
    for x in res[:10]:
        bi = x.get("basic") or {}
        tx = next((t for t in (x.get("taxonomies") or []) if t.get("primary")), (x.get("taxonomies") or [{}])[0] if x.get("taxonomies") else {})
        loc = next((a for a in (x.get("addresses") or []) if a.get("address_purpose") == "LOCATION"), {})
        name = bi.get("organization_name") or " ".join(v for v in (bi.get("first_name"), bi.get("last_name")) if v)
        out.append({"npi": str(x.get("number") or ""), "name": name.title(), "credential": (bi.get("credential") or "").replace(".", ""),
                    "taxonomy": tx.get("desc") or "", "city": (loc.get("city") or "").title(), "state": loc.get("state") or ""})
    return _put(key, {"result": "found" if out else "not_found", "results": out})


def npi_detail(npi: str) -> dict:
    """One NPI from the public NPPES registry, shaped for prefill (name, taxonomy, license, location / mailing address)."""
    if not re.fullmatch(r"\d{10}", npi or ""):
        return {"result": "invalid"}
    hit = _cached("npi:v2:" + npi)
    if hit:
        return hit
    try:
        with httpx.Client(timeout=10, headers=UA) as c:
            res = c.get("https://npiregistry.cms.hhs.gov/api/", params={"version": "2.1", "number": npi}).json().get("results") or []
    except Exception:  # noqa: BLE001
        return {"result": "error"}
    if not res:
        return {"result": "not_found"}
    x = res[0]
    bi = x.get("basic") or {}
    name = bi.get("organization_name") or " ".join(v for v in (bi.get("first_name"), bi.get("last_name")) if v)
    tx = next((t for t in (x.get("taxonomies") or []) if t.get("primary")), (x.get("taxonomies") or [{}])[0] if x.get("taxonomies") else {})
    loc = next((a for a in (x.get("addresses") or []) if a.get("address_purpose") == "LOCATION"), {})
    mail = next((a for a in (x.get("addresses") or []) if a.get("address_purpose") == "MAILING"), {})
    addr = lambda a: {"street1": tc(a.get("address_1") or ""), "street2": tc(a.get("address_2") or ""), "city": tc(a.get("city") or ""),
                      "state": a.get("state") or "", "zip": format_npi_zip(a.get("postal_code") or ""), "phone": a.get("telephone_number") or "",
                      "fax": a.get("fax_number") or ""} if a else {}
    out = {"result": "found" if bi.get("status", "A") == "A" else "inactive", "name": name[:150],
           "enumeration_type": "NPI-2" if x.get("enumeration_type") == "NPI-2" else "NPI-1",
           "taxonomy": " ".join(v for v in (tx.get("code"), tx.get("desc")) if v)[:150], "taxonomy_desc": tx.get("desc") or "",
           "first": bi.get("first_name") or "", "last": bi.get("last_name") or "", "credential": (bi.get("credential") or "").replace(".", ""),
           "organization_name": bi.get("organization_name") or "", "license_state": tx.get("state") or "", "license_number": tx.get("license") or "",
           "location": addr(loc), "mailing": addr(mail)}
    return _put("npi:v2:" + npi, out)
