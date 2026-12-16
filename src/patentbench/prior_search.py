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
import random
import re
import time
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

from . import claude_bridge, db, fetcher, patents

XHR_URL = "https://patents.google.com/xhr/query"
PER_QUERY = 40            # hits read per query (Google Patents page size cap is 100)
MAX_TRIAGE_POOL = 260     # pool lines shown to the triage call
SEARCH_TIMEOUT = 900.0    # a triage over ~260 snippets on opus can take minutes

SEARCH_GAP = 6.0          # s between search calls (+ jitter). 3 s and ~30 queries in a
                          # few minutes got the whole IP Google-"Sorry"-blocked, candidate
                          # page fetches included (2026-12-16) — be gentle.
BLOCK_COOLDOWN = 20 * 60  # after a "Sorry…" page: no Google Patents SEARCH for this long
_last_search = 0.0
_blocked_until = 0.0


class GoogleBlocked(RuntimeError):
    """Google answered with its bot page / 429 / 503 — stop hitting it."""


def google_blocked() -> float:
    """Seconds left on the search circuit-breaker (0 = open)."""
    return max(0.0, _blocked_until - time.monotonic())


def _gp_get(url: str, **params) -> httpx.Response:
    """Throttled GET against Google Patents, sharing the fetcher's process-wide lock so
    the search lane and candidate fetches never burst together. CIRCUIT BREAKER: the
    first 429/503 ("Sorry…" bot page) trips a BLOCK_COOLDOWN pause and raises
    GoogleBlocked — retrying into a block only extends it."""
    global _last_search, _blocked_until
    if google_blocked():
        raise GoogleBlocked(f"Google Patents rate-limited — paused {int(google_blocked() / 60) + 1} min")
    with fetcher._lock:
        fetcher._gap_wait()
        g = SEARCH_GAP + random.uniform(0, 3) - (time.monotonic() - _last_search)
        if g > 0:
            time.sleep(g)
        r = httpx.get(url, params=params or None, headers=fetcher.HEADERS,
                      timeout=fetcher.TIMEOUT, follow_redirects=True)
        _last_search = time.monotonic()
    if r.status_code in (429, 503):
        _blocked_until = time.monotonic() + BLOCK_COOLDOWN
        raise GoogleBlocked(f"Google Patents answered HTTP {r.status_code} (bot block) — "
                            f"search paused {BLOCK_COOLDOWN // 60} min")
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
    "If the benchmark lists MUST (M) and ADDITIONAL (A) features, the user has decided "
    "what matters: the M features ARE the core — a document is only useful if it "
    "discloses them, and higher-weight M features are the more decisive/distinctive "
    "ones (put those in every query, in several vocabularies). A features are bonus "
    "only: a document lacking them is still a hit. So EVERY query is anchored on M "
    "features; about a third of the queries combine the core with ONE high-weight A "
    "feature (to surface documents that also carry it); NO query is built on A "
    "features alone. W (whole-content) items are context, not search targets.\n\n"
    "FIRST build a CONCEPT SET for each M feature (and each A feature you will use): "
    "the words a patent drafter might use for it instead — claim-speak, plain "
    "engineering words, hypernyms and hyponyms (e.g. lightbulb → illumination device, "
    "electric lamp, luminaire, light source), and the wording of machine-translated "
    "CN/JP/KR/DE patents. Build every query from these sets (OR inside a group), so a "
    "document that says the same thing in other words is still found.\n"
    "THEN write {n} DIVERSE queries: the M-core in several vocabularies (claim-speak and "
    "plain engineering words), core + top A features, a CPC-anchored variant, a "
    "function/effect-worded variant (the problem the M-core solves), and the closest "
    "neighbouring application domain.\n"
    "Reply with ONLY JSON: {{\"concepts\":[{{\"feature\":\"M1\",\"terms\":[\"…\"]}}],"
    "\"queries\":[{{\"q\":\"<query>\",\"aim\":\"<which M/A "
    "features it targets, e.g. M2+M3+A5, and why, <=14 words>\"}}]}}"
)

PRIORITY_PROMPT = (
    "Look up patent publication {number} (e.g. on patents.google.com or Espacenet) with "
    "WebSearch and give its EARLIEST PRIORITY date. Reply with ONLY JSON: "
    "{{\"priority_date\":\"YYYY-MM-DD\"}} or {{\"priority_date\":null}} if not found."
)

FALLBACK_PROMPT = (
    "Run these patent searches for us with the WebSearch tool (do NOT fetch pages) (e.g. prefix them with site:patents.google.com, or "
    "rephrase as plain keywords). Report the patent PUBLICATION numbers you actually "
    "see in the results — never invent one.{exclude}\nSEARCHES:\n{queries}\n"
    "Reply with ONLY JSON: {{\"hits\":[{{\"number\":\"...\",\"title\":\"...\","
    "\"snippet\":\"<the result's text as shown, <=300 chars>\",\"query\":<search #>}}]}}"
)

WEB_PROMPT = (
    "You are a patent prior-art searcher with the WebSearch tool. Find patent "
    "PUBLICATIONS (any office: US, EP, WO, CN, JP, KR, DE…) that disclose the core "
    "mechanism of the BENCHMARK below (if MUST (M) features are listed, they ARE the "
    "core; ADDITIONAL (A) features are only a bonus) — think of other vocabularies and adjacent fields "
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
    "For each promising hit say which benchmark features it shows: for every MUST "
    "feature (M1, M2, …) Y = the snippet/title discloses it, P = plausibly present "
    "(implied, or inherent to such a device) — omit the ones that look absent; list the "
    "ADDITIONAL features (A1, A2, …) it plausibly carries. The app scores from these "
    "marks (weighted MUST coverage; ADDITIONAL features only add a bonus, their absence "
    "never counts against a hit), so mark honestly per feature. EVIDENCE: for every "
    "Y give in \"q\" a VERBATIM quote (a few words, copied exactly) from that hit's "
    "title or snippet that shows the feature — a Y without a quote found verbatim "
    "there is downgraded to P by the app. BASIS: for every P and every ADDITIONAL "
    "feature you list, give in \"b\" ONE short sentence (<=25 words) saying what makes "
    "you conclude it is there — cite the snippet/title words it rests on in quotes "
    "(e.g. 'implied by \"cuts power when the cell overheats\"'), or say 'inherent: "
    "<why every such device has it>' when nothing in the text points to it. Also give a holistic "
    "relevance 0-10 (10 = looks like it discloses the whole M combination; 6 = M-core "
    "likely present; 3 = same field only). Judge from the snippet only — this is a "
    "recall screen, a full-text read follows for the picks, so prefer P over omitting "
    "when the snippet is merely silent.\n"
    "{cutoff}Return the best {n} at most (skip anything below relevance 3). {refine}"
    "Reply with ONLY JSON: {{\"picks\":[{{\"number\":\"<exactly as in POOL>\","
    "\"m\":{{\"M1\":\"Y\",\"M2\":\"P\"}},\"q\":{{\"M1\":\"<verbatim words>\"}},"
    "\"b\":{{\"M2\":\"<what makes you conclude it, <=25 words>\",\"A3\":\"<…>\"}},"
    "\"a\":[\"A3\"],"
    "\"relevance\":<0-10>,\"why\":\"<the shared feature(s), <=25 words>\"}}]"
    "{refine_schema}}}"
)
_REFINE_ASK = ("ALSO propose up to {k} REFINED Google Patents queries built from what "
               "the best hits taught you (their vocabulary, CPC classes, assignees' "
               "terms) that would find MORE documents like the best ones — anchored on the "
               "MUST features, never on ADDITIONAL features alone. " + _SYNTAX + " ")
_REFINE_SCHEMA = ",\"refine\":[{\"q\":\"<query>\",\"aim\":\"<why>\"}]"


def _features(bm: dict) -> dict:
    """The benchmark's own M / A / W split (benchmark pane), numbered M1.., A1.., W1..
    A feature without a kind counts as MUST (the app's default)."""
    feats = bm.get("features")                  # db.get_benchmark() parses it to here
    if not isinstance(feats, list):
        try:
            feats = json.loads(bm.get("features_json") or "[]") or []
        except ValueError:
            feats = []
    out = {"M": [], "A": [], "W": []}
    for f in feats:
        if not (isinstance(f, dict) and f.get("name")):
            continue
        k = f.get("kind") if f.get("kind") in ("M", "A", "W") else "M"
        out[k].append({"id": f"{k}{len(out[k]) + 1}", "name": str(f["name"])[:400],
                       "weight": int(f.get("weight") or 1), "sl": f.get("sl")})
    return out


def _features_text(feats: dict) -> str:
    if not any(feats.values()):
        return ""
    parts = []
    if feats["M"]:
        parts.append("MUST features — the core; a useful document discloses these "
                     "(weight 1-5: higher = more decisive/distinctive):\n" + "\n".join(
                         f"{f['id']} [w{f['weight']}] {f['name']}" for f in feats["M"]))
    if feats["A"]:
        parts.append("ADDITIONAL features — bonus only, absence never disqualifies "
                     "(weight 1-5):\n" + "\n".join(
                         f"{f['id']} [w{f['weight']}] {f['name']}" for f in feats["A"][:60]))
    if feats["W"]:
        parts.append("WHOLE-CONTENT context (not search targets):\n" + "\n".join(
            f"{f['id']} {f['name']}" for f in feats["W"][:10]))
    return "\n\nBENCHMARK FEATURES (the user's own split):\n" + "\n\n".join(parts)


# P ("plausibly present", snippet silent) credit. 0.5 squeezed every 11-MUST benchmark
# under the floor — an abstract never quotes 11 features, so the screen's real signal is
# which MUSTs look ABSENT (live run 2026-12-16: a Claude-9/10 hit scored 4.7).
P_CREDIT = 0.75
A_BONUS = 1.5     # max points the ADDITIONAL features can add on top of MUST coverage


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def verify_quotes(pk: dict, hit: dict) -> dict:
    """Keep a MUST 'Y' only when its quote really occurs in the hit's title/snippet
    (normalised: case, punctuation, whitespace). Otherwise Y → P. Returns a copy of
    the pick with the checked marks and the verified quotes."""
    marks = dict(pk.get("m")) if isinstance(pk.get("m"), dict) else {}
    quotes = pk.get("q") if isinstance(pk.get("q"), dict) else {}
    hay = _norm(f"{hit.get('title') or ''} {hit.get('snippet') or ''}")
    basis = {str(k).strip().upper(): str(v)[:300]
             for k, v in (pk.get("b") if isinstance(pk.get("b"), dict) else {}).items() if v}
    ok = {}
    for fid, v in list(marks.items()):
        if not str(v).upper().startswith("Y"):
            continue
        qt = _norm(str(quotes.get(fid) or "").replace("…", " "))
        if len(qt) >= 4 and qt in hay:
            ok[fid] = str(quotes[fid])[:200]
        else:
            marks[fid] = "P"
            # a downgraded Y keeps Claude's claimed evidence as its amber basis
            claimed = str(quotes.get(fid) or "").strip()
            basis.setdefault(fid, (f'Claude cited "{claimed[:160]}" — not found verbatim in the abstract'
                                   if claimed else "Claude marked it shown but gave no quote"))
    return {**pk, "m": marks, "quotes": ok, "basis": basis}


def score_pick(pk: dict, feats: dict) -> dict:
    """App-side score from Claude's per-feature marks, mirroring the workbench ranking:
    weighted MUST coverage (Y=1, P=P_CREDIT) → 0-10, plus up to A_BONUS from ADDITIONAL
    features present (absence never lowers it). Without M features → Claude's holistic
    relevance."""
    marks = pk.get("m") if isinstance(pk.get("m"), dict) else {}
    a_ids = {str(x).strip().upper() for x in (pk.get("a") or []) if x}
    try:
        rel = float(pk.get("relevance") or 0)
    except (TypeError, ValueError):
        rel = 0.0
    m_y = [f["id"] for f in feats["M"] if str(marks.get(f["id"], "")).upper().startswith("Y")]
    m_p = [f["id"] for f in feats["M"] if str(marks.get(f["id"], "")).upper().startswith("P")]
    a_hit = [f["id"] for f in feats["A"] if f["id"] in a_ids]
    if feats["M"]:
        wm = sum(f["weight"] for f in feats["M"])
        cov = sum(f["weight"] for f in feats["M"] if f["id"] in m_y) \
            + P_CREDIT * sum(f["weight"] for f in feats["M"] if f["id"] in m_p)
        score = 10 * cov / wm
        if feats["A"] and a_hit:
            wa = sum(f["weight"] for f in feats["A"])
            score += A_BONUS * sum(f["weight"] for f in feats["A"] if f["id"] in a_hit) / wa
        score = round(min(10.0, score), 1)
    else:
        score = rel
    return {"relevance": score, "claude_relevance": rel, "m_yes": m_y, "m_partial": m_p,
            "a_hit": a_hit, "quotes": pk.get("quotes") or {},
            "basis": {k: v for k, v in (pk.get("basis") or {}).items() if k in set(m_p) | set(a_hit)},
            "m_total": len(feats["M"]), "a_total": len(feats["A"])}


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
        before: str | None = None, n_queries: int = 8, use_web: bool = True,
        use_citations: bool = True, use_google: bool = False,
        state: dict | None = None) -> dict:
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
    feats = _features(bm)
    bm_text = claude_bridge._benchmark_block(bm) + _features_text(feats)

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
    if bm.get("number") and not before:
        # Google blocked/silent → one small Claude WebSearch lookup, so a block never
        # silently drops the prior-art cut-off (bit 2026-12-16: before=None run)
        step(f"priority date of {bm['number']} via Claude web search")
        try:
            pd = _ask(PRIORITY_PROMPT.format(number=bm["number"]), model,
                      tools=["WebSearch"], timeout=240)
            v = str(pd.get("priority_date") or "")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                before = v
        except Exception:
            pass
        if not before:
            step("⚠ priority date unknown — NO prior-art date cut-off in this run")
    st["before"] = before

    # R1 — Claude designs the queries, the app runs them
    step(f"Claude ({model}) is designing {n_queries} search queries")
    qs = _ask(QUERIES_PROMPT.format(n=n_queries) + "\n\n" + bm_text, model)
    queries = [q for q in (qs.get("queries") or []) if isinstance(q, dict) and q.get("q")]
    concepts = [c for c in (qs.get("concepts") or [])
                if isinstance(c, dict) and c.get("feature") and isinstance(c.get("terms"), list)]
    if not queries:
        raise RuntimeError("Claude returned no queries")
    ran: list[dict] = []

    def ex_note() -> str:
        ex = f" Exclude the benchmark itself ({bm['number']}) and its family." if bm.get("number") else ""
        if before:
            ex += f" PRIOR ART ONLY: report only documents with a priority date before {before}."
        return ex

    def run_queries(qlist: list[dict], rnd: int) -> None:
        blocked: list[dict] = []
        for i, q in enumerate(qlist, 1):
            # use_google=False (default since 2026-12-16): queries never touch Google from
            # our IP — 8 xhr queries were enough to get the IP blocked, and then every
            # candidate's full-text FETCH (which has no other source) failed for ~20+ min.
            if not use_google or blocked or google_blocked():
                blocked.append(q)
                continue
            step(f"round {rnd}: query {i}/{len(qlist)} on Google Patents")
            try:
                hits = search_google_patents(q["q"], before)
                n = add_hits(hits, q["q"])
                ran.append({"round": rnd, "q": q["q"], "aim": q.get("aim", ""),
                            "hits": len(hits), "new": n, "via": "google-patents"})
            except GoogleBlocked as e:
                step(str(e))
                blocked.append(q)
            except Exception as e:                                   # one bad query ≠ dead run
                ran.append({"round": rnd, "q": q["q"], "aim": q.get("aim", ""),
                            "hits": 0, "new": 0, "error": str(e)[:200]})
            st["pool"] = len(pool)
        if blocked:   # Google said stop — run the rest through Claude's WebSearch (not our IP)
            step(f"round {rnd}: {len(blocked)} quer(ies) via Claude web search"
                 + ("" if not use_google else " (Google Patents blocked)"))
            try:
                res = _ask(FALLBACK_PROMPT.format(
                    exclude=ex_note(),
                    queries="\n".join(f"{i}. {q['q']}" for i, q in enumerate(blocked, 1))),
                    model, tools=["WebSearch"])
                per: dict[int, list] = {}
                for h in res.get("hits") or []:
                    n_ = patents.canonicalize(str(h.get("number") or ""))
                    if not patents.is_plausible(n_):
                        continue
                    try:
                        qi = int(h.get("query") or 0)
                    except (TypeError, ValueError):
                        qi = 0
                    per.setdefault(qi, []).append({"number": n_, "title": h.get("title") or "",
                                                   "snippet": str(h.get("snippet") or "")[:420],
                                                   "priority_date": "", "assignee": ""})
                for i, q in enumerate(blocked, 1):
                    hits = per.get(i, [])
                    n = add_hits(hits, q["q"])
                    ran.append({"round": rnd, "q": q["q"], "aim": q.get("aim", ""),
                                "hits": len(hits), "new": n, "via": "claude-websearch"})
                n = add_hits(per.get(0, []), "web search")
            except Exception as e:
                for q in blocked:
                    ran.append({"round": rnd, "q": q["q"], "aim": q.get("aim", ""), "hits": 0,
                                "new": 0, "error": f"Google blocked; web fallback failed: {str(e)[:150]}"})
            st["pool"] = len(pool)
    run_queries(queries, 1)

    # web lane — Claude with WebSearch (optional)
    if use_web:
        step("Claude is searching the web for patents the queries may miss")
        try:
            web = _ask(WEB_PROMPT.format(n=20, exclude=ex_note()) + "\n\n" + bm_text, model,
                       tools=["WebSearch"])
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
        cutoff = (f"PRIOR-ART CUT-OFF: only documents with a priority date before {before} "
                  "count. Skip a hit whose date is after it; for a '?' date skip it only when "
                  "the number itself shows a later publication (e.g. US2025…, WO2025…).\n"
                  if before else "")
        p = TRIAGE_PROMPT.format(
            cutoff=cutoff, n=max(max_add * 2, 20),
            refine=_REFINE_ASK.format(k=6) if want_refine else "",
            refine_schema=_REFINE_SCHEMA if want_refine else "")
        return _ask(p + "\n\n" + bm_text + "\n\nPOOL:\n" + _pool_lines(cands), model)

    picks: dict[str, dict] = {}

    def take(res: dict, rnd: int) -> None:
        for pk in res.get("picks") or []:
            b = base(str(pk.get("number") or ""))
            if b not in pool:
                continue                                  # only numbers that really were hits
            h = pool[b]
            sc = score_pick(verify_quotes(pk, h), feats)
            if b not in picks or sc["relevance"] > picks[b]["relevance"]:
                picks[b] = {"number": h["number"], "title": h.get("title") or "",
                            "priority_date": h.get("priority_date") or "",
                            **sc, "why": str(pk.get("why") or "")[:300],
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

    # MUST-driven score first, Claude's holistic view breaks ties
    ranked = sorted(picks.values(), key=lambda p: (-p["relevance"], -p["claude_relevance"]))
    chosen = [p for p in ranked if p["relevance"] >= min_relevance][:max_add]
    step(f"done: {len(chosen)} pick(s) ≥{min_relevance:g} from a pool of {len(pool)}")
    return {"queries": ran, "picks": chosen, "rejected": ranked[len(chosen):][:40],
            "before": before, "pool_size": len(pool),
            "features": {k: len(v) for k, v in feats.items()},
            "meta": {"features": {k: [{"id": f["id"], "name": f["name"][:200],
                                       "weight": f["weight"]} for f in v]
                                  for k, v in feats.items()},
                     "concepts": concepts[:80]}}
