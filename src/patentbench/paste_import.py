"""📋 Paste-in import: turn an answer copied from the Claude app (or any prose that
names publications) into candidates.

Why it exists (2026-12-16): in the Claude app both the web search AND the page
reads run on Anthropic's side, so it finds and reads prior art without our IP
ever touching Google Patents / Espacenet (which block us). The app cannot be
called from a program, so the bridge is the clipboard: the user pastes the
answer, we pull out every publication number together with the sentences that
say WHY it matters, the user confirms, and the numbers enter the tab as ordinary
candidates (source='claude-app') for the usual drill.

No model call, no network: pure text parsing.
"""
from __future__ import annotations

import re
from urllib.parse import unquote

from . import patents

# Two-letter prefixes that are real patent offices. patents.is_plausible() accepts
# ANY two letters + digits, which in free prose also matches part numbers
# ("BQ76952", a TI chip) — so a pasted answer needs the whitelist.
OFFICES = frozenset("""
US EP WO CN JP KR DE FR GB TW AU CA RU SU ES IT NL SE CH AT BE DK FI NO BR MX IN IL
SG HK NZ ZA PL CZ HU PT IE LU GR TR UA EA AP OA AR CL CO PE MY PH TH VN ID DD CS YU
RO BG HR SI SK RS EE LV LT IS MC CY MT SA EG MA
""".split())

_LETTER_KIND = frozenset("CN TW KR JP DE FR GB SU RU".split())
_KIND_RE = re.compile(r"^((?:IT[A-Z]{2}|[A-Z]{2})\d+)([A-Z]\d?)?$")
_GP_TITLE_RE = re.compile(r"^\s*([A-Z]{2}[A-Z0-9]+)\s+-\s+(.+?)\s+-\s+Google Patents\s*$")
_CTX_MAX = 3        # context lines kept per number
_CTX_LEN = 420      # chars per context line


def base(number: str) -> str:
    """Number without its kind code: EP2562905A1 → EP2562905."""
    m = _KIND_RE.match(number)
    return m.group(1) if m else number


def _suspect(number: str) -> str | None:
    """Reasons a match is probably NOT a publication worth fetching."""
    b = base(number)
    digits = b[2:]
    # CN application numbers: 12-13 digits starting with the filing year
    # ("CN 202411630635.X"). Publications are CN + 9 digits (+ kind) or older 7-8.
    if b.startswith("CN") and len(digits) >= 12 and digits[:2] in ("19", "20"):
        return "looks like a Chinese application number (a priority filing), not a publication"
    return None


def _clean_line(line: str) -> str:
    line = re.sub(r"\s+", " ", line).strip()
    return line if len(line) <= _CTX_LEN else line[:_CTX_LEN - 1].rstrip() + "…"


def parse(text: str) -> list[dict]:
    """Every publication named in `text`, in order of first appearance:
    [{number, mentions, title, context:[lines], suspect}]. Variants that differ only
    in kind code (EP…A1 / EP…B1 / bare) are merged; the first one WITH a kind code wins."""
    raw = unquote(text or "")
    # "US 8,885,307 B2" → the digit-group commas would end the match; same-length
    # replacement keeps every offset valid for the context lookup.
    scan = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", " ", raw)

    # line index for context lookup
    starts, pos = [], 0
    lines = raw.split("\n")
    for ln in lines:
        starts.append(pos)
        pos += len(ln) + 1

    def line_at(offset: int) -> int:
        lo, hi = 0, len(starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo

    found: dict[str, dict] = {}     # keyed by base number
    order: list[str] = []

    def add(raw_num: str, offset: int) -> None:
        if re.match(r"^[A-Za-z]{2}\s", raw_num) and len(re.sub(r"\D", "", raw_num)) < 6:
            return                                    # "IN 2023"-style prose
        n = patents.canonicalize(raw_num)
        # canonicalize() drops a trailing single-letter kind code (OCR recovery), but in
        # typed prose "CN 104184132 A" / "CN 2938522 Y" it is real and Google Patents
        # needs it. Offices whose kind codes are a lone letter keep it.
        full = patents.normalize(raw_num)
        if full[:2] in _LETTER_KIND and re.match(r"^[A-Z]{2}\d+[A-Z]$", full) \
                and raw_num.rstrip()[-1].isupper():
            n = full
        if not patents.is_plausible(n):
            return
        if n[:2] not in OFFICES:
            return
        b = base(n)
        it = found.get(b)
        if it is None:
            it = found[b] = {"number": n, "mentions": 0, "title": None,
                             "_lines": [], "_first": offset,
                             "suspect": _suspect(n)}
            order.append(b)
        elif it["number"] == b and n != b:            # upgrade bare → with kind code
            it["number"] = n
        li = line_at(offset)
        if li not in it["_lines"]:
            it["_lines"].append(li)
        it["mentions"] += 1
        it["_first"] = min(it["_first"], offset)

    for rx in patents._URL_NUMBER_RES:
        for m in rx.finditer(scan):
            add(m.group(1), m.start(1))
    for m in patents.NUMBER_RE.finditer(scan):
        add(m.group(1), m.start(1))

    out = []
    for b in sorted(order, key=lambda k: found[k]["_first"]):
        it = found[b]
        it.pop("_first")
        prose, seen = [], set()
        for li in it.pop("_lines"):
            ln = lines[li]
            t = _GP_TITLE_RE.match(ln)
            if t:                                      # search-result line → title only
                if not it["title"] and base(patents.canonicalize(t.group(1))) == b:
                    it["title"] = t.group(2).strip()[:200]
                continue
            c = _clean_line(ln)
            # bare URLs / result-list crumbs carry no reasoning
            if len(c) < 40 or c.lower().startswith(("http", "прочитан", "patents.google.com")):
                continue
            if c not in seen:
                seen.add(c)
                prose.append(c)
        # the longest lines are the argued ones (tables, rankings); keep text order
        keep = set(sorted(prose, key=len, reverse=True)[:_CTX_MAX])
        it["context"] = [c for c in prose if c in keep]
        out.append(it)
    return out


def note_for(item: dict) -> str:
    """The text stored on the candidate: what the pasted answer said about it."""
    return "\n".join(item.get("context") or [])[:1500]
