"""🔎 Claude prior-art search — a lane PARALLEL to the user-proposed candidate list.

The user's lane: they paste / photograph numbers they already know about. This lane
needs no proposal from the user: Claude reads the tab's benchmark and FINDS candidate
prior art itself, then the picks enter the tab as ordinary candidates (source
'claude-search'), fetched by the same token-free pipeline as a manual add.

Recall and precision stay separate (patent-search-pipeline doctrine):
  R0 seeds   — the benchmark's own citations on Google Patents (examiner + applicant
               cited art, cited-by): free, high-yield, no model call.
  R1 queries — Claude writes Google Patents boolean queries from the benchmark's
               features; THE APP runs them on Google Patents' JSON search endpoint
               (structured hits, not web-search guesswork), optionally cut off at the
               benchmark's priority date.
  web        — optional: Claude with the WebSearch tool hunts publications the
               query lane might miss (different vocabulary, non-English families).
  triage     — Claude ranks the pooled hits (title + abstract snippet + how many
               queries hit it) against the benchmark, 0-10, and proposes REFINED
               queries from what it saw.
  R2         — the refined queries run; new hits are triaged the same way.
The picks at/above the relevance floor (capped) are added as candidates. Triage is a
recall screen on snippets, NOT a verdict: the full-text deep read (🏆 deep-compare)
still decides — every pick carries its 'why' and the query that found it.
"""
from __future__ import annotations

import json
import re
import time
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

from . import claude_bridge, db, fetcher, patents

XHR_URL = "https://patents.google.com/xhr/query"
PER_QUERY = 30            # hits read per query (Google Patents page size cap is 100)
MAX_TRIAGE_POOL = 260     # pool lines shown to the triage call
SEARCH_TIMEOUT = 900.0    # a triage over ~260 snippets on opus can take minutes

SEARCH_GAP = 3.0          # s between search calls: ~10 back-to-back queries at the
                          # fetcher's 1.2 s gap drew HTTP 503 on round 2 (2026-12-16)
_RETRY_WAITS = (10, 30, 75)
_last_search = 0.0


def _gp_get(url: str, **params) -> httpx.Response:
    """Throttled GET against Google Patents — shares the fetcher's process-wide lock so
    the search lane and the candidate fetches never burst together; backs off and
    retries on 429/503 (Google's rate-limit answers)."""
    global _last_search
    for i, wait in enumerate((0, *_RETRY_WAITS)):
        if wait:
            time.sleep(wait)
        with fetcher._lock:
            fetcher._gap_wait()
            g = SEARCH_GAP - (time.monotonic() - _last_search)
            if g > 0:
                time.sleep(g)
            r = httpx.get(url, params=params or None, headers=fetcher.HEADERS,
                          timeout=fetcher.TIMEOUT, follow_redirects=True)
            _last_search = time.monotonic()
        if r.status_code not in (429, 503):
            return r
    return r


def _strip_html(s: str | None) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    s = (s.replace("&hellip;", "…").replace("&amp;", "&").replace("&quot;", '"')
          .replace("&#39;", "'").replace("&lt;", "<").replace("&gt;", ">"))
    return re.sub(r"\s+", " ", s).strip()


def base(number: str) -> str:
    return db._number_base(patents.normalize(number or ""))


def search_google_patents(query: str, before: str | None = None,
                          num: int = PER_QUERY) -> list[dict]:
    """Run one Google Patents query (their own search syntax) → hits
    [{number,title,snippet,priority_date,assignee}]. `before` = 'YYYY-MM-DD' keeps
    only documents with an earlier PRIORITY date (prior art)."""
    inner = f"q={query}&num={num}&oq={query}"
    if before:
        inner += f"&before=priority:{before.replace('-', '')}"
    r = _gp_get(f"{XHR_URL}?url={quote(inner, safe='')}&exp=")
    if r.status_code != 200:
        raise RuntimeError(f"Google Patents search HTTP {r.status_code}")
    data = r.json()
    hits = []
    for cl in (data.get("results") or {}).get("cluster") or []:
        for res in cl.get("result") or []:
            p = res.get("patent") or {}
            m = re.match(r"patent/([A-Z0-9]+)/", res.get("id") or "")
            num_ = patents.canonicalize(m.group(1)) if m else ""
            if not num_ or not patents.is_plausible(num_):
                continue
            hits.append({"number": num_, "title": _strip_html(p.get("title")),
                         "snippet": _strip_html(p.get("snippet"))[:420],
                         "priority_date": p.get("priority_date") or "",
                         "assignee": _strip_html(p.get("assignee"))[:60]})
    return hits


def benchmark_meta(number: str) -> dict:
    """Priority date + cited/citing publications of a benchmark NUMBER, scraped from
    its Google Patents page. Never raises — {} on any failure."""
    try:
        r = _gp_get(f"https://patents.google.com/patent/{number}/en")
        if r.status_code != 200:
            return {}
        s = BeautifulSoup(r.text, "html.parser")
        pd = next((t.get_text(strip=True) for t in s.select("[itemprop=priorityDate]")
                   if t.get_text(strip=True)), "")
        cites: dict[str, dict] = {}
        for prop, kind in (("backwardReferencesOrig", "cited by examiner/applicant"),
                           ("backwardReferencesFamily", "cited in family"),
                           ("forwardReferencesOrig", "cites the benchmark"),
                           ("forwardReferencesFamily", "cites the family")):
            for row in s.select(f"tr[itemprop={prop}]"):
                pn = row.select_one("[itemprop=publicationNumber]")
                if not pn:
                    continue
                n = patents.canonicalize(pn.get_text(strip=True))
                if not patents.is_plausible(n) or n in cites:
                    continue
                t = row.select_one("[itemprop=title]")
                pdt = row.select_one("[itemprop=priorityDate]")
                cites[n] = {"number": n, "title": t.get_text(" ", strip=True) if t else "",
                            "snippet": f"({kind})", "assignee": "",
                            "priority_date": pdt.get_text(strip=True) if pdt else ""}
        return {"priority_date": pd, "citations": list(cites.values())}
    except Exception:
        return {}


# ---------------------------------------------------------------- prompts

_SYNTAX = (
    "GOOGLE PATENTS QUERY SYNTAX: words separated by spaces are ANDed; group synonyms "
    "with OR inside parentheses: (cover OR lid OR cap) (terminal OR pole OR post); "
    "\"exact phrase\" in double quotes; a CPC class as CPC=H01M50/147 (or a group "
    "prefix such as CPC=H01M50/1*). Keep each query 2-4 concept groups — too many "
    "ANDed groups returns nothing, too few returns noise. English only (Google Patents "
    "machine-translates CN/JP/KR/DE)."
)

QUERIES_PROMPT = (
    "You are a professional patent prior-art searcher. Below is the BENCHMARK "
    "invention of a search project. Design the search that finds the documents most "
    "likely to anticipate it or to combine into it — the CORE mechanism (what makes it "
    "work), not just the field.\n\n" + _SYNTAX + "\n\n"
    "Write {n} DIVERSE queries: core mechanism in several vocabularies (claim-speak and "
    "plain engineering words), the core with its most distinctive secondary feature, "
    "a CPC-anchored variant, a function/effect-worded variant (the problem it "
    "solves), and the closest neighbouring application domain.\n"
    "Reply with ONLY JSON: {{\"queries\":[{{\"q\":\"<query>\",\"aim\":\"<what it "
    "targets, <=12 words>\"}}]}}"
)

WEB_PROMPT = (
    "You are a patent prior-art searcher with the WebSearch tool. Find patent "
    "PUBLICATIONS (any office: US, EP, WO, CN, JP, KR, DE…) that disclose the core "
    "mechanism of the BENCHMARK below — think of other vocabularies and adjacent fields "
    "a keyword query would miss. Run several searches. Do not invent numbers: only "
    "report publication numbers you actually saw in a search result.{exclude}\n"
    "Reply with ONLY JSON: {{\"hits\":[{{\"number\":\"<publication number with kind "
    "code if shown>\",\"title\":\"...\",\"why\":\"<what it shares, <=20 words>\"}}]}} "
    "(at most {n} hits)."
)

TRIAGE_PROMPT = (
    "You are screening patent search hits for a prior-art search on the BENCHMARK "
    "below. Each POOL line is: number | priority date | assignee | title | abstract "
    "snippet | hits=how many of the search queries returned it (a weak signal).\n"
    "Rate each hit's likelihood of disclosing the benchmark's CORE mechanism / its "
    "features, 0-10 (10 = looks like it discloses the whole claimed combination; 6 = "
    "core mechanism likely present; 3 = same field only). Judge from the snippet only "
    "— this is a recall screen, a full-text read follows for the picks, so prefer "
    "letting a plausible hit through over discarding it.\n"
    "Return the best {n} at most (skip anything below 3). {refine}"
    "Reply with ONLY JSON: {{\"picks\":[{{\"number\":\"<exactly as in POOL>\","
    "\"relevance\":<0-10>,\"why\":\"<the shared feature(s), <=25 words>\"}}]"
    "{refine_schema}}}"
)
_REFINE_ASK = ("ALSO propose up to {k} REFINED Google Patents queries built from what "
               "the best hits taught you (their vocabulary, CPC classes, assignees' "
               "terms) that would find MORE documents like the best ones. " + _SYNTAX + " ")
_REFINE_SCHEMA = ",\"refine\":[{\"q\":\"<query>\",\"aim\":\"<why>\"}]"


def _features_text(bm: dict) -> str:
    try:
        feats = json.loads(bm.get("features_json") or "[]") or []
    except ValueError:
        feats = []
    lines = [f"- {f.get('name')}" + (f" (weight {f['weight']})" if f.get("weight") else "")
             for f in feats if isinstance(f, dict) and f.get("name")]
    return ("\n\nBENCHMARK FEATURES (decomposed):\n" + "\n".join(lines[:60])) if lines else ""


def _json_from(answer: str) -> dict:
    """The first JSON object in a model answer (tolerates ``` fences / prose)."""
    t = answer or ""
    m = re.search(r"\{.*\}", t, re.S)
    if not m:
        raise ValueError("no JSON in the model's answer")
    return json.loads(m.group(0))


def _ask(prompt: str, model: str, tools: list[str] | None = None,
         timeout: float = SEARCH_TIMEOUT) -> dict:
    extra = ["--allowedTools", *tools] if tools else None
    res = claude_bridge._run_claude(prompt, model, extra_args=extra, timeout=timeout)
    if res.get("error"):
        raise RuntimeError(res["error"])
    return _json_from(res["answer"])


def _pool_lines(pool: list[dict]) -> str:
    return "\n".join(
        f"{h['number']} | {h.get('priority_date') or '?'} | {h.get('assignee') or '-'} | "
        f"{h.get('title') or '-'} | {h.get('snippet') or '-'} | hits={len(h['queries'])}"
        for h in pool)


# ---------------------------------------------------------------- the run

def run(tab_id: int, model: str, *, max_add: int = 25, min_relevance: float = 5,
        before: str | None = None, n_queries: int = 10, use_web: bool = True,
        use_citations: bool = True, state: dict | None = None) -> dict:
    """The whole search for one tab. Updates `state` (progress shown by the UI) and
    returns {queries, picks, before, pool_size}. Adding the picks to the tab is the
    CALLER's job (it owns the fetch pipeline)."""
    st = state if state is not None else {}

    def step(msg: str) -> None:
        st["step"] = msg
        st.setdefault("log", []).append(f"{time.strftime('%H:%M:%S')} {msg}")

    bm = db.get_benchmark(tab_id, full=True)
    if not bm or bm.get("status") != "ready":
        raise RuntimeError("benchmark is not ready — set it first")
    bm_text = claude_bridge._benchmark_block(bm) + _features_text(bm)

    # exclusions: everything already in the tab + the benchmark itself (by kindless base)
    have = {base(d["number"]) for d in db.list_documents(tab_id)}
    bm_base = base(bm.get("number") or "")
    if bm_base:
        have.add(bm_base)

    pool: dict[str, dict] = {}

    def add_hits(hits: list[dict], label: str) -> int:
        new = 0
        for h in hits:
            b = base(h["number"])
            if not b or b in have:
                continue
            if b not in pool:
                pool[b] = {**h, "queries": []}
                new += 1
            if label not in pool[b]["queries"]:
                pool[b]["queries"].append(label)
        return new

    # R0 — benchmark citations + priority date
    if bm.get("number") and (use_citations or not before):
        step(f"reading {bm['number']} on Google Patents (priority date, citations)")
        meta = benchmark_meta(bm["number"])
        if not before and meta.get("priority_date"):
            before = meta["priority_date"]
        cites = meta.get("citations") or []
        if before:   # prior art only: drop citing (later) docs and anything dated after
            cut = before
            cites = [c for c in cites if "cites the" not in c["snippet"]
                     and not (c.get("priority_date") and c["priority_date"] >= cut)]
        if use_citations and cites:
            n = add_hits(cites, "citation")
            step(f"citations: {len(cites)} usable, {n} new")
    st["before"] = before

    # R1 — Claude designs the queries, the app runs them
    step(f"Claude ({model}) is designing {n_queries} search queries")
    qs = _ask(QUERIES_PROMPT.format(n=n_queries) + "\n\n" + bm_text, model)
    queries = [q for q in (qs.get("queries") or []) if isinstance(q, dict) and q.get("q")]
    if not queries:
        raise RuntimeError("Claude returned no queries")
    ran: list[dict] = []

    def run_queries(qlist: list[dict], rnd: int) -> None:
        for i, q in enumerate(qlist, 1):
            step(f"round {rnd}: query {i}/{len(qlist)} on Google Patents")
            try:
                hits = search_google_patents(q["q"], before)
                n = add_hits(hits, q["q"])
                ran.append({"round": rnd, "q": q["q"], "aim": q.get("aim", ""),
                            "hits": len(hits), "new": n})
            except Exception as e:                                   # one bad query ≠ dead run
                ran.append({"round": rnd, "q": q["q"], "aim": q.get("aim", ""),
                            "hits": 0, "new": 0, "error": str(e)[:200]})
            st["pool"] = len(pool)
    run_queries(queries, 1)

    # web lane — Claude with WebSearch (optional)
    if use_web:
        step("Claude is searching the web for patents the queries may miss")
        try:
            ex = ""
            if bm.get("number"):
                ex = f" Exclude the benchmark itself ({bm['number']}) and its family."
            if before:
                ex += f" PRIOR ART ONLY: report only documents with a priority date before {before}."
            web = _ask(WEB_PROMPT.format(n=20, exclude=ex) + "\n\n" + bm_text, model,
                       tools=["WebSearch", "WebFetch"])
            hits = []
            for h in web.get("hits") or []:
                n_ = patents.canonicalize(str(h.get("number") or ""))
                if patents.is_plausible(n_):
                    hits.append({"number": n_, "title": h.get("title") or "",
                                 "snippet": f"(web) {h.get('why') or ''}",
                                 "priority_date": "", "assignee": ""})
            n = add_hits(hits, "web search")
            ran.append({"round": 1, "q": "(Claude web search)", "aim": "other vocabularies",
                        "hits": len(hits), "new": n})
        except Exception as e:
            ran.append({"round": 1, "q": "(Claude web search)", "aim": "", "hits": 0,
                        "new": 0, "error": str(e)[:200]})
        st["pool"] = len(pool)

    def triage(cands: list[dict], want_refine: bool) -> dict:
        cands = sorted(cands, key=lambda h: -len(h["queries"]))[:MAX_TRIAGE_POOL]
        if not cands:
            return {"picks": [], "refine": []}
        p = TRIAGE_PROMPT.format(
            n=max(max_add * 2, 20),
            refine=_REFINE_ASK.format(k=6) if want_refine else "",
            refine_schema=_REFINE_SCHEMA if want_refine else "")
        return _ask(p + "\n\n" + bm_text + "\n\nPOOL:\n" + _pool_lines(cands), model)

    picks: dict[str, dict] = {}

    def take(res: dict, rnd: int) -> None:
        for pk in res.get("picks") or []:
            b = base(str(pk.get("number") or ""))
            if b not in pool:
                continue                                  # only numbers that really were hits
            try:
                rel = float(pk.get("relevance") or 0)
            except (TypeError, ValueError):
                rel = 0
            h = pool[b]
            if b not in picks or rel > picks[b]["relevance"]:
                picks[b] = {"number": h["number"], "title": h.get("title") or "",
                            "priority_date": h.get("priority_date") or "",
                            "relevance": rel, "why": str(pk.get("why") or "")[:300],
                            "found_by": h["queries"][:3], "round": rnd}

    step(f"Claude is screening {len(pool)} hits (round 1)")
    seen1 = set(pool)
    t1 = triage(list(pool.values()), want_refine=True)
    take(t1, 1)

    # R2 — refined queries, triage only the NEW hits
    refine = [q for q in (t1.get("refine") or []) if isinstance(q, dict) and q.get("q")]
    if refine:
        run_queries(refine, 2)
        fresh = [h for b, h in pool.items() if b not in seen1]
        if fresh:
            step(f"Claude is screening {len(fresh)} new hits (round 2)")
            take(triage(fresh, want_refine=False), 2)

    ranked = sorted(picks.values(), key=lambda p: -p["relevance"])
    chosen = [p for p in ranked if p["relevance"] >= min_relevance][:max_add]
    step(f"done: {len(chosen)} pick(s) ≥{min_relevance:g} from a pool of {len(pool)}")
    return {"queries": ran, "picks": chosen, "rejected": ranked[len(chosen):][:40],
            "before": before, "pool_size": len(pool)}
