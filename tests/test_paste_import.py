"""📋 Paste-in import: numbers + reasons out of an answer copied from the Claude app."""
import time

import patentbench.db as db
from patentbench import paste_import

ANSWER = """EP4746243A1 - OVERCURRENT PROTECTION METHOD FOR A BATTERY PACK - Google Patents find the best prior art
EP2017917A2 - Software-implemented overcurrent protection embedded in a battery pack - Google Patents
patents.google.com
https://patents.google.com/patent/US9203249B2/en
Bottom line: the strongest single reference I found for claim 1 is EP 2 562 905 A1 (Makita, published 27.02.2013), with EP 3 151 329 A1 (Hitachi Koki, 2017) and EP 2 017 917 A2 (Black & Decker, 2009) as back-ups.
Effective date: the earliest priority is CN 202411630635.X of 14.11.2024, so all documents below are prior art.
I read its US counterpart (US 8,885,307 / US 2013/0033790 A1, published 07.02.2013); the EP member is EP 2 562 895 B1.
The BQ76952 datasheet (2020-2021) shows separate thresholds, e.g. 68 A/10 ms and 56 A/80 ms, in 2023 too.
CN 104184132 A (Sino Wealth, 2014): two or three overcurrent points; utility models were plain delay circuits (e.g. CN 2938522 Y).
"""


def test_parse_numbers_kinds_and_noise():
    items = paste_import.parse(ANSWER)
    nums = [i["number"] for i in items]
    assert nums[0] == "EP4746243A1"                       # text order, not URL-first
    for n in ("EP2017917A2", "US9203249B2", "EP2562905A1", "EP3151329A1",
              "US8885307", "US20130033790A1", "EP2562895B1",
              "CN104184132A", "CN2938522Y"):              # digit-group commas, CN letter kinds
        assert n in nums, n
    assert not any(n.startswith("BQ") or n.startswith("IN") for n in nums)   # chip part / prose
    by = {i["number"]: i for i in items}
    assert by["EP2017917A2"]["mentions"] == 2             # spaced + compact form merged
    assert by["EP2017917A2"]["title"].startswith("Software-implemented")
    assert "strongest single reference" in by["EP2562905A1"]["context"][0]
    assert by["CN202411630635X"]["suspect"]               # priority application, not a publication


def test_paste_import_preview_then_add(client):
    tid = client.post("/api/tabs", json={"name": "t"}).json()["id"]
    db.add_documents(tid, ["EP3151329A1"])
    pv = client.post(f"/api/tabs/{tid}/paste-import", json={"text": ANSWER}).json()["items"]
    by = {i["number"]: i for i in pv}
    assert by["EP3151329A1"]["in_tab"] == "EP3151329A1"
    assert len(db.list_documents(tid)) == 1               # preview adds nothing
    r = client.post(f"/api/tabs/{tid}/paste-import",
                    json={"text": ANSWER, "numbers": ["EP2562905A1", "EP3151329A1", "XX1"]}).json()
    assert [p["number"] for p in r["added"]] == ["EP2562905A1"]   # in-tab + unknown skipped
    docs = {d["number"]: d for d in db.list_documents(tid)}
    assert docs["EP2562905A1"]["source"] == "claude-app"
    assert "strongest single reference" in docs["EP2562905A1"]["import_note"]
    for _ in range(100):                                  # background fetch (stubbed)
        if db.list_documents(tid)[-1]["status"] == "fetched":
            break
        time.sleep(0.05)
    assert db.list_documents(tid)[-1]["status"] == "fetched"
    assert any("Paste-in import" in m["text"] for m in db.list_messages(tid))
