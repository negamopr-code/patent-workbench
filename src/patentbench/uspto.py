"""US full text from the USPTO's own Patent Public Search (ppubs.uspto.gov) — no Google.

Added 2026-12-16: Google Patents blocks our IP after a burst of requests, and then
every candidate fetch fails with HTTP 503 for 20+ minutes. US grants (USPAT), US
pre-grant publications (US-PGPUB) and old OCR'd patents (USOCR) can be read from the
USPTO instead: free, no key. The flow is what the public web app itself does:

  POST /api/users/me/session  (body "-1")        → X-Access-Token header + caseId
  POST /api/searches/searchWithBeFamily  q="<digits>.pn."  → hits (guid, type, kindCode)
       (ignorePersist=False so the query gets an id the document call needs)
  GET  /api/patents/highlight/<guid>?queryId=…&source=<type>&includeSections=true
       → abstractHtml, claimsHtml, briefHtml (field/background/summary), descriptionHtml

Returns the same dict shape as fetcher._fetch_publication: {title, abstract, claims,
description, figure_urls} | {error, status}.
"""
from __future__ import annotations

import re
import threading
import time

import httpx
from bs4 import BeautifulSoup

BASE = "https://ppubs.uspto.gov/api"
GAP = 2.0                      # s between USPTO calls — be a polite client
TIMEOUT = 45.0
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "Chrome/120.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}
MAX_FIELD = 200_000

_lock = threading.Lock()
_last = 0.0
_session: dict = {}            # {"token", "case", "at"}
SESSION_TTL = 20 * 60

_US_RE = re.compile(r"^US(?:RE)?(\d{4,11})([A-Z]\d?)?$")


def is_us(number: str) -> bool:
    return bool(_US_RE.match((number or "").upper().replace(" ", "").replace("-", "")))


def _split(number: str) -> tuple[str, str]:
    """'US20220115892A1' → ('20220115892', 'A1'); 'US9035610' → ('9035610', '')."""
    m = _US_RE.match(number.upper().replace(" ", "").replace("-", ""))
    if not m:
        raise ValueError(f"not a US number: {number}")
    digits, kind = m.group(1), m.group(2) or ""
    if len(digits) == 11:                       # pre-grant publication: YYYY + 7 digits
        return digits, kind
    return digits.lstrip("0") or digits, kind


def _wait() -> None:
    global _last
    g = GAP - (time.monotonic() - _last)
    if g > 0:
        time.sleep(g)
    _last = time.monotonic()


def _new_session(cl: httpx.Client) -> None:
    _wait()
    r = cl.post(f"{BASE}/users/me/session", content="-1",
                headers={"Content-Type": "application/json"})
    r.raise_for_status()
    tok = r.headers.get("x-access-token")
    if not tok:
        raise RuntimeError("USPTO session gave no access token")
    _session.update(token=tok, case=r.json()["userCase"]["caseId"], at=time.monotonic())


def _search_body(q: str, case: int) -> dict:
    return {
        "start": 0, "pageCount": 20, "sort": "date_publ desc",
        "docFamilyFiltering": "noFiltering", "searchType": 1,
        "familyIdEnglishOnly": True, "familyIdFirstPreferred": "US-PGPUB",
        "familyIdSecondPreferred": "USPAT", "familyIdThirdPreferred": "FPRS",
        "showDocPerFamilyPref": "showEnglish", "queryId": 0, "tagDocSearch": False,
        "query": {
            "caseId": case, "hl_snippets": "2", "op": "OR", "q": q, "queryName": q,
            "highlights": "1", "qt": "brs", "spellCheck": False, "viewName": "tile",
            "plurals": True, "britishEquivalents": True,
            "databaseFilters": [{"databaseName": n, "countryCodes": []}
                                for n in ("US-PGPUB", "USPAT", "USOCR")],
            "searchType": 1, "ignorePersist": False, "userEnteredQuery": q,
        },
    }


def _call(cl: httpx.Client, method: str, url: str, **kw) -> httpx.Response:
    """One authenticated call; a stale/expired token gets ONE fresh session + retry."""
    for attempt in (0, 1):
        if not _session or attempt or time.monotonic() - _session["at"] > SESSION_TTL:
            _new_session(cl)
        _wait()
        r = cl.request(method, url, headers={"X-Access-Token": _session["token"],
                                             **kw.pop("headers", {})}, **kw)
        if r.status_code not in (401, 403):
            return r
    return r


def _text(html: str, keep_breaks: bool = True) -> str:
    if not html:
        return ""
    if keep_breaks:
        html = re.sub(r"<br\s*/?>", "\n", html)
    t = BeautifulSoup(html, "lxml").get_text()
    t = re.sub(r"[ \t ]+", " ", t)
    return "\n".join(line.strip() for line in t.splitlines() if line.strip())


def _description(brief_html: str, desc_html: str) -> str:
    """briefHtml = field / background / summary, descriptionHtml = drawings + detailed
    description. USPTO numbers paragraphs '(12)'; store them as '[0012]' like the
    Google path so the paragraph references stay uniform."""
    lines = (_text(brief_html) + "\n" + _text(desc_html)).splitlines()
    out = [re.sub(r"^\((\d{1,4})\)\s*", lambda m: f"[{int(m.group(1)):04d}] ", ln)
           for ln in lines]
    return "\n\n".join(out)


def _claims(html: str) -> str:
    return "\n\n".join(c for c in (_text(html).splitlines()) if c)


def fetch_us(number: str) -> dict:
    """Full text of one US publication from the USPTO. {title, abstract, claims,
    description, figure_urls} | {error, status}."""
    try:
        digits, kind = _split(number)
    except ValueError as e:
        return {"error": str(e), "status": None}
    with _lock:
        try:
            with httpx.Client(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True) as cl:
                if not _session or time.monotonic() - _session["at"] > SESSION_TTL:
                    _new_session(cl)      # the search body carries the session's caseId
                r = _call(cl, "POST", f"{BASE}/searches/searchWithBeFamily",
                          json=_search_body(f"{digits}.pn.", _session["case"]))
                if r.status_code != 200:
                    return {"error": f"USPTO search HTTP {r.status_code}", "status": r.status_code}
                res = r.json()
                hits = res.get("patents") or []
                if kind:     # several kinds share a number (A1 vs B1/B2) — honour the asked one
                    same = [h for h in hits if (h.get("kindCode") or [""])[0] == kind]
                    hits = same or hits
                if not hits:
                    return {"error": "not found at the USPTO", "status": 404}
                h = hits[0]
                qid = (res.get("query") or {}).get("id") or 0
                r = _call(cl, "GET", f"{BASE}/patents/highlight/{h['guid']}",
                          params={"queryId": qid, "source": h.get("type") or "USPAT",
                                  "includeSections": "true", "uniqueId": ""})
                if r.status_code != 200:
                    return {"error": f"USPTO document HTTP {r.status_code}",
                            "status": r.status_code}
                d = r.json()
        except (httpx.HTTPError, ValueError, KeyError, RuntimeError) as exc:
            return {"error": f"USPTO fetch failed: {exc.__class__.__name__}: {exc}",
                    "status": None}
    title = _text(d.get("inventionTitle") or "", keep_breaks=False)
    abstract = _text(d.get("abstractHtml") or "", keep_breaks=False)
    claims = _claims(d.get("claimsHtml") or "")
    description = _description(d.get("briefHtml") or "", d.get("descriptionHtml") or "")
    if not (abstract or claims or description):
        return {"error": "USPTO document has no text (image-only / OCR record?)", "status": None}
    return {"title": title[:2000], "abstract": abstract[:MAX_FIELD],
            "claims": claims[:MAX_FIELD], "description": description[:MAX_FIELD],
            "figure_urls": []}
