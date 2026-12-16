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
    r = client.post(f"/api/tabs/{tid}/claude-search", json={"min_relevance": 5})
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
    client.post(f"/api/tabs/{tid}/claude-search", json={"dry_run": True, "use_web": False})
    s = _wait(client, tid)
    assert s["runs"][0]["status"] == "done", s["runs"][0]
    assert s["runs"][0]["picks"] and not db.list_documents(tid)


def test_claude_search_needs_ready_benchmark(client):
    tid = client.post("/api/tabs", json={"name": "t"}).json()["id"]
    assert client.post(f"/api/tabs/{tid}/claude-search", json={}).status_code == 400
