"""🔎 Claude prior-art search lane — orchestration with every bridge stubbed."""
import time

import patentbench.db as db
from patentbench import prior_search


def _bm(tid, number="EP4746243"):
    db.set_benchmark(tid, "number", number=number)
    db.update_benchmark(tid, status="ready", title="Overcurrent protection",
                        claims="1. A battery pack with an overcurrent switch.")


def _stub_search(monkeypatch, in_tab=()):
    hits = {
        "q1": [{"number": "US1111111B2", "title": "close", "snippet": "s", "priority_date": "2020-01-01", "assignee": ""},
               {"number": "EP4746243A1", "title": "the benchmark itself", "snippet": "", "priority_date": "", "assignee": ""},
               {"number": "CN2222222A", "title": "already in tab", "snippet": "", "priority_date": "", "assignee": ""}],
        "q2": [{"number": "JP3333333A", "title": "far", "snippet": "", "priority_date": "", "assignee": ""}],
        "r1": [{"number": "KR4444444B1", "title": "refined", "snippet": "", "priority_date": "", "assignee": ""}],
    }
    seen_before = []
    monkeypatch.setattr(prior_search, "search_google_patents",
                        lambda q, before=None, num=30: (seen_before.append(before), hits.get(q, []))[1])
    monkeypatch.setattr(prior_search, "benchmark_meta", lambda n: {
        "priority_date": "2024-11-14",
        "citations": [{"number": "US5555555A1", "title": "cited", "snippet": "(cited)", "priority_date": "", "assignee": ""}]})

    def ask(prompt, model, tools=None, timeout=0):
        if "Design the search" in prompt:
            return {"queries": [{"q": "q1", "aim": "core"}, {"q": "q2", "aim": "field"}]}
        if tools:
            return {"hits": [{"number": "WO2020123456A1", "title": "web", "why": "same switch"}]}
        if "REFINED" in prompt:
            assert "EP4746243A1" not in prompt.split("POOL:")[1]   # benchmark excluded
            for n in in_tab:                                         # already-present excluded
                assert n not in prompt.split("POOL:")[1]
            return {"picks": [{"number": "US1111111B2", "relevance": 8, "why": "same switch"},
                              {"number": "JP3333333A", "relevance": 2, "why": "field only"},
                              {"number": "US5555555A1", "relevance": 6, "why": "cited art"},
                              {"number": "US9999999B2", "relevance": 9, "why": "hallucinated"}],
                    "refine": [{"q": "r1", "aim": "more"}]}
        return {"picks": [{"number": "KR4444444B1", "relevance": 7, "why": "refined hit"}]}
    monkeypatch.setattr(prior_search, "_ask", ask)
    return seen_before


def _wait(client, tid):
    for _ in range(200):
        s = client.get(f"/api/tabs/{tid}/claude-search/status").json()
        if not s["running"]:
            return s
        time.sleep(0.05)
    raise AssertionError("claude search never finished")


def test_claude_search_adds_picks_as_tagged_candidates(client, monkeypatch):
    tid = client.post("/api/tabs", json={"name": "t"}).json()["id"]
    _bm(tid)
    db.add_documents(tid, ["CN2222222A"])
    seen_before = _stub_search(monkeypatch, in_tab=("CN2222222A",))
    r = client.post(f"/api/tabs/{tid}/claude-search", json={"min_relevance": 5, "use_google": True})
    assert r.status_code == 200
    s = _wait(client, tid)
    run = s["runs"][0]
    assert run["status"] == "done", run
    assert run["before"] == "2024-11-14" and set(seen_before) == {"2024-11-14"}
    picked = [p["number"] for p in run["picks"]]
    assert picked == ["US1111111B2", "KR4444444B1", "US5555555A1"]   # sorted, floor 5, no hallucination
    assert "JP3333333A" in [p["number"] for p in run["rejected"]]
    docs = {d["number"]: d["source"] for d in db.list_documents(tid)}
    assert docs["US1111111B2"] == "claude-search" and docs["CN2222222A"] == "manual"
    assert "JP3333333A" not in docs and "US9999999B2" not in docs
    # hand-add a rejected one
    client.post(f"/api/tabs/{tid}/claude-search/add", json={"numbers": ["JP3333333A"]})
    assert {d["number"]: d["source"] for d in db.list_documents(tid)}["JP3333333"] == "claude-search"
    for _ in range(200):     # let the background fetch threads finish before the next test's DB
        if all(d["status"] != "pending" for d in db.list_documents(tid)):
            break
        time.sleep(0.05)


def test_claude_search_dry_run_adds_nothing(client, monkeypatch):
    tid = client.post("/api/tabs", json={"name": "t"}).json()["id"]
    _bm(tid)
    _stub_search(monkeypatch)
    client.post(f"/api/tabs/{tid}/claude-search", json={"dry_run": True, "use_web": False, "use_google": True})
    s = _wait(client, tid)
    assert s["runs"][0]["status"] == "done", s["runs"][0]
    assert s["runs"][0]["picks"] and not db.list_documents(tid)


def test_claude_search_needs_ready_benchmark(client):
    tid = client.post("/api/tabs", json={"name": "t"}).json()["id"]
    assert client.post(f"/api/tabs/{tid}/claude-search", json={}).status_code == 400


def test_score_follows_must_additional_split():
    f = {"M": [{"id": "M1", "weight": 5}, {"id": "M2", "weight": 1}],
         "A": [{"id": "A1", "weight": 3}, {"id": "A2", "weight": 3}], "W": []}
    full = prior_search.score_pick({"m": {"M1": "Y", "M2": "Y"}, "relevance": 4}, f)
    assert full["relevance"] == 10.0                     # all MUSTs → 10 regardless of Claude
    rich_a = prior_search.score_pick({"m": {"M2": "Y"}, "a": ["A1", "A2"], "relevance": 9}, f)
    assert rich_a["relevance"] < 5                       # ADDITIONAL can't stand in for MUST
    no_a = prior_search.score_pick({"m": {"M1": "Y", "M2": "P"}}, f)
    with_a = prior_search.score_pick({"m": {"M1": "Y", "M2": "P"}, "a": ["A1"]}, f)
    assert with_a["relevance"] > no_a["relevance"]       # A only ever adds
    assert prior_search.score_pick({"relevance": 6}, {"M": [], "A": [], "W": []})["relevance"] == 6


def test_features_split_and_prompt():
    import json as _j
    raw = [{"name": "core", "weight": 5, "kind": "M"}, {"name": "extra", "weight": 2, "kind": "A"},
           {"name": "untyped", "weight": 1}]
    assert prior_search._features({"features_json": _j.dumps(raw)}) == prior_search._features({"features": raw})
    f = prior_search._features({"features": raw})        # the shape db.get_benchmark() returns
    assert [x["id"] for x in f["M"]] == ["M1", "M2"] and [x["id"] for x in f["A"]] == ["A1"]
    t = prior_search._features_text(f)
    assert "MUST features" in t and "M1 [w5] core" in t and "A1 [w2] extra" in t


def test_google_block_falls_back_to_claude_websearch(client, monkeypatch):
    tid = client.post("/api/tabs", json={"name": "t"}).json()["id"]
    _bm(tid)
    calls = {"gp": 0}

    def blocked(q, before=None, num=30):
        calls["gp"] += 1
        raise prior_search.GoogleBlocked("HTTP 503")
    monkeypatch.setattr(prior_search, "search_google_patents", blocked)

    def ask(prompt, model, tools=None, timeout=0):
        if "Design the search" in prompt:
            return {"queries": [{"q": "q1"}, {"q": "q2"}, {"q": "q3"}]}
        if "SEARCHES:" in prompt:
            return {"hits": [{"number": "US7777777B2", "title": "fb", "snippet": "fallback hit", "query": 2}]}
        if tools:
            return {"hits": []}
        return {"picks": [{"number": "US7777777B2", "relevance": 7, "why": "x"}]}
    monkeypatch.setattr(prior_search, "_ask", ask)
    client.post(f"/api/tabs/{tid}/claude-search", json={"dry_run": True, "use_citations": False, "use_google": True})
    run = _wait(client, tid)["runs"][0]
    assert run["status"] == "done", run
    assert calls["gp"] == 1                                   # breaker: no hammering after the block
    via = {q["q"]: q.get("via") for q in run["queries"]}
    assert via["q2"] == "claude-websearch" and via["q3"] == "claude-websearch"
    assert [p["number"] for p in run["picks"]] == ["US7777777B2"]


def test_quote_verification_downgrades_unquoted_yes():
    hit = {"title": "Battery pack", "snippet": "an overcurrent counter is incremented while discharging"}
    pk = {"m": {"M1": "Y", "M2": "Y"}, "q": {"M1": "Overcurrent counter is incremented", "M2": "made-up words"}}
    v = prior_search.verify_quotes(pk, hit)
    assert v["m"] == {"M1": "Y", "M2": "P"} and list(v["quotes"]) == ["M1"]


def test_run_reads_benchmark_features_from_db(client, monkeypatch):
    """Regression: get_benchmark() returns parsed 'features' (not features_json) — the
    first live run scored with M:0 A:0 because of that."""
    tid = client.post("/api/tabs", json={"name": "t"}).json()["id"]
    _bm(tid)
    db.set_benchmark_feature_list(tid, [{"name": "overcurrent switch", "weight": 5, "kind": "M"},
                                        {"name": "cooling fan", "weight": 2, "kind": "A"}])
    _stub_search(monkeypatch)
    client.post(f"/api/tabs/{tid}/claude-search", json={"dry_run": True})
    run = _wait(client, tid)["runs"][0]
    assert run["status"] == "done", run
    assert [f["id"] for f in run["meta"]["features"]["M"]] == ["M1"]
    assert [f["id"] for f in run["meta"]["features"]["A"]] == ["A1"]


def test_default_search_never_queries_google(client, monkeypatch):
    """Default lane: queries go through Claude WebSearch only — our IP never runs a
    Google Patents search (8 queries got it blocked, killing every candidate fetch)."""
    tid = client.post("/api/tabs", json={"name": "t"}).json()["id"]
    _bm(tid)

    def no_google(q, before=None, num=30):
        raise AssertionError("Google Patents queried by default")
    monkeypatch.setattr(prior_search, "search_google_patents", no_google)
    tools_seen = []

    def ask(prompt, model, tools=None, timeout=None):
        tools_seen.append(tools)
        if "SEARCHES:" in prompt:
            return {"hits": [{"number": "US7777777B2", "title": "t", "snippet": "s", "query": 1}]}
        if "POOL:" in prompt:
            return {"picks": [], "refine": []}
        return {"queries": [{"q": "a AND b", "aim": "x"}], "concepts": []}
    monkeypatch.setattr(prior_search, "_ask", ask)
    client.post(f"/api/tabs/{tid}/claude-search", json={"dry_run": True, "use_web": False,
                                                       "use_citations": False, "before": "2020-01-01"})
    for _ in range(200):
        if not client.get(f"/api/tabs/{tid}/claude-search/status").json()["running"]:
            break
        time.sleep(0.02)
    run = client.get(f"/api/tabs/{tid}/claude-search/status").json()["runs"][0]
    assert run["status"] == "done", run
    assert all(q.get("via") == "claude-websearch" for q in run["queries"]), run["queries"]
    assert all("WebFetch" not in (t or []) for t in tools_seen)     # WebFetch = our IP


def test_amber_marks_carry_a_reason():
    feats = {"M": [{"id": "M1", "weight": 1}, {"id": "M2", "weight": 1}, {"id": "M3", "weight": 1}],
             "A": [{"id": "A1", "weight": 1}], "W": []}
    hit = {"title": "Battery pack", "snippet": "cuts power when the cell overheats"}
    pk = {"m": {"M1": "Y", "M2": "P", "M3": "Y"}, "q": {"M1": "cuts power", "M3": "thermal model"},
          "b": {"m2": 'implied by "cell overheats"', "A1": "inherent: every pack has a housing"},
          "a": ["A1"], "relevance": 6}
    sc = prior_search.score_pick(prior_search.verify_quotes(pk, hit), feats)
    assert sc["m_yes"] == ["M1"] and sc["m_partial"] == ["M2", "M3"]
    assert sc["basis"]["M2"] == 'implied by "cell overheats"'
    assert "thermal model" in sc["basis"]["M3"] and "not found verbatim" in sc["basis"]["M3"]
    assert sc["basis"]["A1"].startswith("inherent")
    assert "M1" not in sc["basis"]                 # green cells use their quote, not a basis
