#!/usr/bin/env python3
"""Run the class-limited EPO OPS searches and write one CSV per query.

  python3 scripts/ops_search.py            # all queries -> ops-results/q1_....csv ...
  python3 scripts/ops_search.py q9 q10     # only these queries
  python3 scripts/ops_search.py --check    # only test that OPS is reachable and the keys work

Keys are read from secrets/epo-ops.env and are sent only to ops.epo.org.
OPS searches title+abstract only, 100 results per page, 2000 per query; a query
with more than 2000 hits is split by publication date automatically.
"""
import base64, csv, datetime as dt, json, pathlib, re, sys, time
import urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent.parent
BASE = "https://ops.epo.org/3.2"
D0, D1 = dt.date(1990, 1, 1), dt.date(2023, 5, 31)
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) ops-client"}

QUERIES = [
    ("q1_H02H7-18",  'cpc=H02H7/18 and ta any "shunt trip release tripping"'),
    ("q2_H02H1-06",  'cpc=H02H1/06 and ta any "shunt trip release tripping"'),
    ("q3_H02H3-05",  'cpc=H02H3/05 and ta any "shunt trip release coil"'),
    ("q4_H02H3-24",  'cpc=H02H3/24 and ta any "shunt release"'),
    ("q5_H01H47-00", 'cpc=H01H47/00 and ta any "trip release breaker"'),
    ("q6_H02J7-00",  'cpc=H02J7/00 and ta all "circuit breaker" and ta any "shunt trip release"'),
    ("q7_normally-closed", 'ta all "normally closed" and ta any "shunt trip release" and ta any "battery storage"'),
    ("q8_failsafe",  'ta any "fail-safe failsafe watchdog" and ta any "shunt trip" and cpc=H02H'),
    # --- round 2 (2026-12-18). "/low" = the group with all its subgroups.
    ("q9_H02J7-00-low",   'cpc=H02J7/00/low and ta any "breaker" and ta any "shunt trip tripping release"'),
    ("q10_H02H3-24-low",  'cpc=H02H3/24/low and ta any "trip release breaker"'),
    ("q11_H01H83-20-low", 'cpc=H01H83/20/low and ta any "relay contact switch" and ta any "fail failure loss monitoring"'),
    ("q12_H01H47-00-low", 'cpc=H01H47/00/low and ta any "trip release" and ta any "fail failure loss"'),
    ("q13_H02H1-06-low",  'cpc=H02H1/06/low and ta any "battery storage"'),
    ("q14_H02J9-06-low",  'cpc=H02J9/06/low and ta any "shunt trip release"'),
    ("q15_normally-closed-supply-loss", 'ta all "normally closed" and ta any "trip release tripping" and '
        'ta any "converter transformer supply module" and ta any "loss fail failure outage"'),
    # ta any "self-powered" is read as self OR powered (31,963 hits) -> exact phrase
    ("q16_self-powered",  'ta="self-powered" and ta any "shunt trip release"'),
    ("q17_trip-coil-supervision", 'ta all "trip coil" and ta any "supervision monitoring integrity" and ta any "pulse periodic test"'),
    # applicant: pa any "ALPHA ESS" would match every "ALPHA ..." (13,335 hits) -> exact phrase
    ("q18_applicant-ALPHA-ESS",  'pa="ALPHA ESS"', dt.date(2015, 1, 1), D1),
    ("q19_applicant-NEOVOLTAIC", 'pa any "NEOVOLTAIC"', dt.date(2015, 1, 1), D1),
    ("q20_after-priority", '(cpc=H02H7/18/low or cpc=H02J7/00/low) and ta any "shunt trip release" and ta any "breaker"',
        dt.date(2023, 6, 1), dt.date(2024, 12, 31)),
]


class TokenExpired(Exception):
    pass


class TooWide(Exception):
    pass


def keys():
    env = dict(l.strip().split("=", 1) for l in (ROOT / "secrets/epo-ops.env").read_text().splitlines()
               if "=" in l and not l.startswith("#"))
    return env["EPO_OPS_KEY"].strip('"\''), env["EPO_OPS_SECRET"].strip('"\'')


def http(req):
    for attempt in range(40):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            body = e.read()
            if e.code == 404:
                return 404, body, e.headers
            if e.headers.get("cf-mitigated") or b"Just a moment" in body:
                sys.exit("BLOCKED: Cloudflare in front of ops.epo.org refuses this internet address "
                         "(VPN / data-centre address). Switch the VPN off or exclude ops.epo.org, then rerun.")
            if e.code == 400 and b"invalid_access_token" in body:
                raise TokenExpired()
            if e.code in (403, 429, 503) and attempt < 39:     # OPS throttling / "too busy to serve robots": wait it out
                time.sleep(30); continue
            sys.exit(f"OPS error {e.code}: {body[:300]!r}")
    sys.exit("OPS: gave up after retries")


def token():
    k, s = keys()
    req = urllib.request.Request(BASE + "/auth/accesstoken", data=b"grant_type=client_credentials", headers={
        **UA, "Authorization": "Basic " + base64.b64encode(f"{k}:{s}".encode()).decode(),
        "Content-Type": "application/x-www-form-urlencoded"})
    return json.loads(http(req)[1])["access_token"]


def strip_ns(root):
    for el in root.iter():
        el.tag = el.tag.split("}")[-1]
    return root


def text(el):
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def pick_lang(els):
    els = list(els)
    return next((e for e in els if e.get("lang") == "en"), els[0] if els else None)


_TOK, _TOK_AT = None, 0.0


def page(tok, cql, start):
    url = f"{BASE}/rest-services/published-data/search/abstract,biblio?" + urllib.parse.urlencode(
        {"q": cql, "Range": f"{start}-{start + 99}"})
    global _TOK, _TOK_AT                             # OPS tokens live ~20 min: renew at 15
    if time.time() - _TOK_AT > 900:
        _TOK, _TOK_AT = token(), time.time()
    try:
        status, body, _ = http(urllib.request.Request(url, headers={**UA, "Authorization": "Bearer " + _TOK}))
    except TokenExpired:                             # expired while waiting out a busy period
        _TOK, _TOK_AT = token(), time.time()
        status, body, _ = http(urllib.request.Request(url, headers={**UA, "Authorization": "Bearer " + _TOK}))
    if status == 404:
        return 0, []
    root = strip_ns(ET.fromstring(body))
    total = int(root.find(".//biblio-search").get("total-result-count", "0"))
    rows = []
    for d in root.iter("exchange-document"):
        pub = d.find(".//publication-reference/document-id[@document-id-type='docdb']")
        names = [text(a.find(".//name")) for a in d.findall(".//applicants/applicant[@data-format='epodoc']")] \
            or [text(a.find(".//name")) for a in d.findall(".//applicants/applicant")]
        rows.append({
            "publication": f"{d.get('country')}{d.get('doc-number')}{d.get('kind')}",
            "title": text(pick_lang(d.findall(".//invention-title"))),
            "applicant": "; ".join(dict.fromkeys(n for n in names if n)),
            "publication_date": text(pub.find("date")) if pub is not None else "",
            "abstract": text(pick_lang(d.findall("abstract"))),
        })
    return total, rows


def run(tok, base, a, b, out):
    cql = f'{base} and pd within "{a:%Y%m%d} {b:%Y%m%d}"'
    total, rows = page(tok, cql, 1)
    if total > 10000:                                # a query this wide is a mistake, and paging it gets us blocked as a robot
        raise TooWide(total)
    if total > 2000 and a < b:                       # over the OPS cap: split the date range
        mid = a + (b - a) // 2
        run(tok, base, a, mid, out); run(tok, base, mid + dt.timedelta(days=1), b, out)
        return
    got = len(rows)
    while rows:
        for r in rows:
            out.setdefault(r["publication"], r)
        if got >= min(total, 2000):
            break
        time.sleep(6)                                # OPS allows ~15 searches a minute
        _, rows = page(tok, cql, got + 1); got += len(rows)


def main():
    tok = token()
    if "--check" in sys.argv:
        total, _ = page(tok, 'ta all "shunt trip"', 1)
        print(f"OK: keys accepted, OPS reachable (test query: {total} hits)"); return
    outdir = ROOT / "ops-results"; outdir.mkdir(exist_ok=True)
    only = [a for a in sys.argv[1:] if not a.startswith("-")]      # e.g. q9 q10 ... ; none = all
    for name, base, *dates in QUERIES:
        if only and name.split("_")[0] not in only:
            continue
        out = {}
        try:
            run(tok, base, *(dates or (D0, D1)), out)
        except TooWide as e:
            print(f"{name}: SKIPPED, {e.args[0]} hits - far too wide, narrow the query   [{base}]"); continue
        with open(outdir / f"{name}.csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, ["publication", "title", "applicant", "publication_date", "abstract"])
            w.writeheader(); w.writerows(out.values())
        print(f"{name}: {len(out)} documents -> {outdir / (name + '.csv')}   [{base}]")
        time.sleep(6)


if __name__ == "__main__":
    main()
