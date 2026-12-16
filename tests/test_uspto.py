"""USPTO (ppubs) source for US full text — parsing + the US-first / Google-fallback order."""
from patentbench import fetcher, uspto


def test_split_numbers():
    assert uspto._split("US20220115892A1") == ("20220115892", "A1")
    assert uspto._split("US9035610") == ("9035610", "")
    assert uspto._split("US10205198B2") == ("10205198", "B2")
    assert uspto.is_us("US20130027828") and not uspto.is_us("CN108028438")
    assert not uspto.is_us("JP7427599B2")


def test_text_shapes():
    d = uspto._description("TECHNICAL FIELD<br />(1) Field text.<br />(2) More.",
                           "DETAILED<br />(12) <b>130</b>: circuit.")
    assert "[0001] Field text." in d and "[0012] 130: circuit." in d
    c = uspto._claims("1. A tool comprising a motor.  <br /> 2. The tool of claim 1.")
    assert c == "1. A tool comprising a motor.\n\n2. The tool of claim 1."


def test_us_first_then_google_fallback(monkeypatch):
    monkeypatch.setenv("PB_USPTO", "1")
    calls = []
    monkeypatch.setattr(fetcher, "_fetch_publication",
                        lambda n: calls.append(n) or {"title": "G", "abstract": "g",
                                                      "claims": "", "description": ""})
    monkeypatch.setattr(uspto, "fetch_us", lambda n: {"title": "U", "abstract": "u",
                                                      "claims": "1.", "description": "d",
                                                      "figure_urls": []})
    assert fetcher.fetch_document("US9035610")["title"] == "U" and not calls
    assert fetcher.fetch_document("CN108028438")["title"] == "G"      # non-US → Google
    monkeypatch.setattr(uspto, "fetch_us", lambda n: {"error": "not found at the USPTO",
                                                      "status": 404})
    assert fetcher.fetch_document("US9035610")["title"] == "G"        # USPTO miss → Google
    monkeypatch.setattr(fetcher, "_fetch_publication",
                        lambda n: {"error": "Google Patents HTTP 503", "status": 503})
    err = fetcher.fetch_document("US9035610")["error"]
    assert "USPTO: not found" in err and "Google: Google Patents HTTP 503" in err
