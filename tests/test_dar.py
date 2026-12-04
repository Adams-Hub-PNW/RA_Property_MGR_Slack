import json
from datetime import datetime, date
from zoneinfo import ZoneInfo

import pytest

from ruby import rentroll, gdocs, dar_extract
from ruby.dar import DarBook, detect_prop
from ruby.core import Ruby
from ruby.store import JsonStore
from tests.test_ruby import FakeSlack

TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 4, 16, 0, tzinfo=TZ)

ROLL = b"""Heritage Grove Rent Roll
Run date,12/04/2026
Unit,Unit Type,Sq Ft,Resident,Status,Market Rent,Lease Rent,Balance
A101,1BR,700,Maria Lopez,Occupied,1500,1450,0
A102,1BR,700,Tom Reed,Occupied,1500,1400,350.50
A103,1BR,700,VACANT,Vacant-Unleased,1500,,0
A104,2BR,950,Jo Kim,Notice-Unrented,1900,1850,0
A105,2BR,950,Al Ray,Notice-Rented,1900,1850,0
A106,2BR,950,,Vacant-Leased,1900,,0
A107,2BR,950,Sam Poe,Eviction,1900,1800,1800
A108,Studio,500,Model,Model,1200,,0
Total,,,,,,,
"""
PRICING = b"Floor Plan,Sq Ft,Market Rent\n1BR,700,1525\n2BR,950,1925\n"


def roll(code="HG"):
    return rentroll.parse_file("HG rent roll.csv", ROLL)


# ------------------------------------------------------------ rent roll
def test_parse_and_metrics():
    p = roll()
    assert p.kind == "rent_roll" and len(p.units) == 8
    m = rentroll.compute_metrics({u["unit"]: u for u in p.units})
    assert m["total_units"] == 8 and m["occupied"] == 5          # A101 A102 A104 A105 A107
    assert m["on_notice"] == 2 and m["notice_unrented"] == 1
    assert m["vacant_physical"] == 2 and m["vacant_leased"] == 1 and m["nonrev"] == 1
    assert m["vacant"] == 1                                      # A103 only: A106 is leased
    assert m["leased_units"] == 5 - 1 + 1                        # occupied - unrented notice + preleased
    assert m["availability"] == 1 + 2                            # vacant A103 + on notice A104 + eviction A107
                                                                 # (A105 is on notice but already re-leased: excluded)
    assert m["evictions"] == 1
    assert m["delinquent_units"] == 2 and m["delinquent_total"] == 2150.5
    assert m["vacancy_loss"] == 1500 + 1900                      # A103 + A106 at market
    assert m["occupancy_pct"] == 62.5


def test_pricing_plan_level_fills_market_rent():
    p = rentroll.parse_file("pricing.csv", PRICING)
    assert p.kind == "pricing" and p.plans["2BR"]["market"] == 1925
    m = rentroll.compute_metrics({"X1": {"unit": "X1", "plan": "2BR", "status": "vacant"}}, p.plans)
    assert m["vacancy_loss"] == 1925


def test_bad_files_give_plain_errors():
    with pytest.raises(rentroll.ParseError, match="PDF"):
        rentroll.parse_file("x.pdf", b"%PDF")
    with pytest.raises(rentroll.ParseError, match="headings"):
        rentroll.parse_file("x.csv", b"hello\nworld\n")


def test_xlsx(tmp_path):
    import openpyxl, io
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["Unit", "Status", "Market Rent", "Balance"]); ws.append(["B1", "Occupied", 1000, 0])
    ws.append(["B2", "Vacant", 1000, 0])
    buf = io.BytesIO(); wb.save(buf)
    p = rentroll.parse_file("rent roll.xlsx", buf.getvalue())
    assert [u["status"] for u in p.units] == ["occupied", "vacant"]


def test_detect_prop():
    assert detect_prop("Heritage Grove rent roll") == "HG"
    assert detect_prop("peak 88 pricing") == "P88"
    assert detect_prop("both heritage and peak") is None and detect_prop("rent roll") is None


# ------------------------------------------------------------ book: replay, undo, applications
def book(tmp_path):
    return DarBook(JsonStore(str(tmp_path / "s.json")))


def test_events_replay_over_roll_and_undo(tmp_path):
    b = book(tmp_path)
    b.load_upload("HG", roll(), NOW.replace(hour=8))
    assert b.metrics("HG")["occupied"] == 5
    uid = b.add_events([{"type": "move_out", "prop": "HG", "unit": "A101"},
                        {"type": "notice", "prop": "HG", "unit": "A102"},
                        {"type": "lease", "prop": "HG", "unit": "A103", "name": "Dee"}], NOW)
    m = b.metrics("HG")
    assert m["occupied"] == 4 and m["vacant_physical"] == 3 and m["vacant_leased"] == 2 and m["vacant"] == 1
    assert m["on_notice"] == 3 and m["notice_unrented"] == 2
    assert b.undo(uid, NOW)
    assert b.metrics("HG")["occupied"] == 5


def test_new_roll_supersedes_earlier_events(tmp_path):
    b = book(tmp_path)
    b.load_upload("HG", roll(), NOW.replace(hour=8))
    b.add_events([{"type": "move_out", "prop": "HG", "unit": "A101"}], NOW.replace(hour=9))
    b.load_upload("HG", roll(), NOW.replace(hour=10))             # fresh roll is truth
    assert b.metrics("HG")["occupied"] == 5


def test_unknown_unit_warns_not_guesses(tmp_path):
    b = book(tmp_path)
    b.load_upload("HG", roll(), NOW.replace(hour=8))
    b.add_events([{"type": "notice", "prop": "HG", "unit": "Z999"}], NOW)
    assert any("Z999" in w for w in b.metrics("HG")["warnings"])


def test_rent_ready_follows_vacancy(tmp_path):
    b = book(tmp_path)
    b.load_upload("HG", roll(), NOW.replace(hour=8))
    b.add_events([{"type": "rent_ready", "prop": "HG", "unit": "A103", "ready": True},
                  {"type": "rent_ready", "prop": "HG", "unit": "A101", "ready": True}], NOW)   # A101 is occupied
    assert b.metrics("HG")["rent_ready"] == 1
    b.add_events([{"type": "move_in", "prop": "HG", "unit": "A106"}], NOW)
    assert b.metrics("HG")["rent_ready"] == 1


def test_applications_lifecycle(tmp_path):
    b = book(tmp_path)
    d = lambda h: NOW.replace(hour=h)
    b.add_events([{"type": "application", "prop": "HG", "name": "Maria", "unit": "A103", "status": "pending"},
                  {"type": "application", "prop": "HG", "name": "Ben", "status": "pending"}], d(9))
    b.add_events([{"type": "application", "prop": "HG", "name": "Maria", "status": "approved_standard"},
                  {"type": "application", "prop": "HG", "name": "Ben", "status": "cancelled"}], d(11))
    v, _, _ = b.dar_values("HG", NOW.date())
    assert (v["pending_apps"], v["approved_std"], v["cancelled_apps"], v["cancels_week"]) == ("0", "1", "1", "1")
    b.add_events([{"type": "lease", "prop": "HG", "unit": "A103", "name": "Maria"}], d(14))
    v, _, _ = b.dar_values("HG", NOW.date())
    assert v["approved_std"] == "0" and v["new_leases_today"] == "1" and v["leases_week"] == "1"


def test_dar_values_traffic_and_needs(tmp_path):
    b = book(tmp_path)
    b.load_upload("HG", roll(), NOW)
    b.add_events([
        {"type": "prospect", "prop": "HG", "name": "Maria", "source": "Web", "contact": "call", "toured": True,
         "floor_plan": "1x1", "unit_toured": "A103", "tour_details": "Liked the kitchen.", "objections": "Price."},
        {"type": "prospect", "prop": "HG", "name": "Ben", "source": "Zillow", "contact": "sms"},
        {"type": "prospect", "prop": "HG", "name": "Cy", "source": "Web", "contact": "walk_in", "no_show": True},
        {"type": "contact", "prop": "HG", "contact": "call", "count": 2},
        {"type": "rent_ready", "prop": "HG", "unit": "A103", "ready": False,
         "text": "in need of balcony repair, pending bid approval."}], NOW)
    v, needs, extra = b.dar_values("HG", NOW.date())
    assert v["new_prospects"] == "3"
    assert (v["p_email"], v["p_call"], v["p_sms"], v["p_walkin"]) == ("0", "3", "1", "1")   # method, not lead source
    assert v["top_source"] == "Web" and v["tours"] == "1" and v["no_shows"] == "1"
    assert v["occupancy"] == "62.5%" and v["property_name"] == "Heritage Grove Apartments" and v["yardi"] == ""
    assert v["rent_ready_note"] == "* A103 in need of balcony repair, pending bid approval."
    assert any("Yardi" in n for n in needs)
    assert [r["name"] for r in extra["prospects"]] == ["Maria"]     # no-shows and bare contacts get no block
    assert extra["prospects"][0]["tour_details"] == "Liked the kitchen."


def test_stated_numbers_override_for_today_and_ties_list_both_sources(tmp_path):
    b = book(tmp_path)
    b.load_upload("HG", roll(), NOW)
    b.add_events([{"type": "set_field", "prop": "HG", "field": "availability", "value": "11"},
                  {"type": "prospect", "prop": "HG", "name": "A", "source": "Property Website"},
                  {"type": "prospect", "prop": "HG", "name": "B", "source": "Zillow"}], NOW)
    v, _, _ = b.dar_values("HG", NOW.date())
    assert v["availability"] == "11" and v["top_source"] == "Property Website, Zillow"
    v, _, _ = b.dar_values("HG", date(2026, 12, 5))                  # tomorrow: back to computed
    assert v["availability"] == "3"


def test_goal_gap_and_recommendation(tmp_path):
    b = book(tmp_path)
    b.load_upload("HG", roll(), NOW)
    b.add_events([{"type": "goal", "prop": "HG", "occupancy_pct": 95}], NOW)
    m = b.metrics("HG")
    assert m["goal"] == 95 and m["goal_gap_units"] == 3           # ceil(.95*8)=8, occupied 5
    assert "3 more move-in" in b.rule_recommendations("HG", NOW.date())


# ------------------------------------------------------------ google doc filling
TEMPLATE = """DAILY ACTIVITY REPORT 

[date]
Prepared by: Roxanne Adams
Property Name: 
Number of units: 
Current Occupancy: 
Leased: 
On notice: 
Evictions: 
Availability: 
Make Ready Status
Total # of Vacant Units: 
Total # of Rent Ready Units: 
Has Yardi been updated to reflect accurate make ready / turn schedule dates: 
Traffic Details
Top Traffic Source: 
New Prospects Today:    Email:   Call:  SMS:  Walk in:
Total Tours:  
Total No-Shows:  
New Leases (today):  
Pending Applications:   Cancelled Applications:    
Approved Applications (standard deposit):          Approved Application (conditional): 
Notices Received (today):  
New Leases (total this week):  
Cancels/Denials (for the current week): 
Notices Received (for the current week): 
Reasons for Prospects Not Leasing: 
Prospect Name:                        Lead source:                   Status:                                              Move In Timeline:      Desired Floor Plan:   Unit Toured: 
Tour Details: 
Objections: 
Recommendations for Performance Improvements:  """.split("\n")


def to_doc(text: str) -> dict:
    """Flat text (index = doc index - 1) -> Docs API JSON, one run per paragraph."""
    content, pos = [{"sectionBreak": {}, "startIndex": 0, "endIndex": 1}], 1
    for line in text.split("\n")[:-1] if text.endswith("\n") else text.split("\n"):
        seg = line + "\n"
        content.append({"startIndex": pos, "endIndex": pos + len(seg), "paragraph": {"elements": [
            {"startIndex": pos, "endIndex": pos + len(seg), "textRun": {"content": seg}}]}})
        pos += len(seg)
    return {"body": {"content": content}, "revisionId": "rev1"}


def apply(text: str, reqs: list[dict]) -> tuple[str, list]:
    """Tiny Docs simulator: delete / insert on the flat text. Returns new text and the bold ranges seen."""
    bolds = []
    for r in reqs:
        if "deleteContentRange" in r:
            a, b = (r["deleteContentRange"]["range"][k] - 1 for k in ("startIndex", "endIndex"))
            assert 0 <= a <= b < len(text), "must never delete the final newline"
            text = text[:a] + text[b:]
        elif "insertText" in r:
            i = r["insertText"]["location"]["index"] - 1
            text = text[:i] + r["insertText"]["text"] + text[i:]
        elif "updateTextStyle" in r and r["updateTextStyle"]["textStyle"].get("bold") is True:
            rg = r["updateTextStyle"]["range"]
            bolds.append(text[rg["startIndex"] - 1: rg["endIndex"] - 1])
    return text, bolds


VALUES = {"property_name": "Heritage Grove Apartments", "units": "8", "occupancy": "62.5%", "leased": "62.5%",
          "on_notice": "2", "evictions": "1", "availability": "2", "vacant": "3", "rent_ready": "1",
          "yardi": "Yes", "top_source": "Walk In", "new_prospects": "3", "p_email": "0", "p_call": "1",
          "p_sms": "0", "p_walkin": "2", "tours": "1", "no_shows": "1", "new_leases_today": "1", "pending_apps": "0",
          "cancelled_apps": "1", "approved_std": "1", "approved_cond": "0", "notices_today": "1",
          "leases_week": "2", "cancels_week": "1", "notices_week": "3", "recommendations": "Push turns."}
PROSPECTS = [{"name": "Maria", "source": "Web", "status": "Toured", "move_in": "Jan", "floor_plan": "1x1",
              "unit_toured": "A103", "tour_details": "Maria loved it.", "objections": "No washer."},
             {"name": "Ben", "source": "Zillow", "tour_details": "Ben viewed online."}]


def fill(text, values=VALUES, prospects=PROSPECTS):
    plan = gdocs.plan_fill(to_doc(text), values, prospects, "12/04/2026")
    return apply(text, plan.requests) + (plan,)


def lines_of(text): return {l.split(":")[0]: l for l in text.split("\n") if ":" in l}


def test_fill_template():
    text, bolds, plan = fill("\n".join(TEMPLATE) + "\n")
    assert plan.missing == []
    L = text.split("\n")
    assert L[2] == "12/04/2026"
    assert "Prepared by: Roxanne Adams" in L                        # untouched
    assert "Property Name: Heritage Grove Apartments" in L and "Number of units: 8" in L
    assert "Current Occupancy: 62.5%" in L and "Total No-Shows: 1" in L
    assert "Make Ready Status" in L and "Traffic Details" in L        # headings untouched
    assert any(l.startswith("New Prospects Today: 3") and "Email: 0" in l and "Walk in: 2" in l for l in L)
    assert any(l.startswith("Pending Applications: 0") and "Cancelled Applications: 1" in l for l in L)
    assert any(l.startswith("Approved Applications (standard deposit): 1") and
               "Approved Application (conditional): 0" in l for l in L)
    assert "Notices Received (today): 1" in L and "Notices Received (for the current week): 3" in L
    assert "Cancels/Denials (for the current week): 1" in L
    i = L.index("Prospect Name: Maria    Lead source: Web    Status: Toured    Move In Timeline: Jan    "
                "Desired Floor Plan: 1x1    Unit Toured: A103")
    assert L[i + 1:i + 3] == ["Tour Details: Maria loved it.", "Objections: No washer."]     # per-prospect block
    assert L[i + 3].startswith("Prospect Name: Ben    Lead source: Zillow")
    assert L[i + 4] == "Tour Details: Ben viewed online." and L[i + 5] == "Objections: "
    assert L[i + 6] == "Recommendations for Performance Improvements: Push turns."
    assert "Recommendations for Performance Improvements: Push turns." in L
    assert text.endswith("\n") and {"Prospect Name:", "Tour Details:", "Objections:"} <= set(bolds)


def test_refill_overwrites_yesterday_and_resizes_prospects():
    once, _, _ = fill("\n".join(TEMPLATE) + "\n")
    v2 = dict(VALUES, units="9", tours="")
    twice, _, plan = fill(once, v2, [{"name": "Zed", "source": "Email", "tour_details": "Zed called."}])
    assert plan.missing == []
    assert "Number of units: 9" in twice and "Number of units: 8" not in twice
    assert "Total Tours:" in twice.split("\n") or "Total Tours: " in twice
    assert twice.count("Prospect Name:") == 1 and "Maria" not in twice and "Zed" in twice
    assert twice.count("Tour Details:") == 1 and twice.count("Objections:") == 1 and "No washer" not in twice
    assert twice.count("Heritage Grove Apartments") == 1            # nothing duplicated


def test_no_prospects_leaves_one_blank_row():
    text, _, _ = fill("\n".join(TEMPLATE) + "\n", prospects=[])
    assert text.count("Prospect Name:") == 1 and text.count("Tour Details:") == 1 and "Maria" not in text


def test_missing_label_reported():
    t = "\n".join(l for l in TEMPLATE if not l.startswith("Objections")) + "\n"
    _, _, plan = fill(t)
    assert plan.missing == ["prospects"]
    t = "\n".join(l for l in TEMPLATE if not l.startswith("Total No-Shows")) + "\n"
    assert fill(t)[2].missing == []                                 # no-shows line is optional


class FakeResp:
    def __init__(self, code=200, body=None): self.status_code, self._b, self.text = code, body or {}, "x"
    def json(self): return self._b


class FakeSession:
    def __init__(self, text): self.text, self.posts, self.code = text, [], 200
    def get(self, url): return FakeResp(self.code, to_doc(self.text))
    def post(self, url, json): self.posts.append((url, json)); self.text, _ = apply(self.text, json["requests"]); return FakeResp()


def test_client_fill_uses_revision_and_reports_access_errors():
    s = FakeSession("\n".join(TEMPLATE) + "\n")
    g = gdocs.GoogleDocs(s, "ruby@x.iam.gserviceaccount.com")
    g.fill("DOC", VALUES, PROSPECTS, "12/04/2026")
    assert s.posts[0][0].endswith("DOC:batchUpdate")
    assert s.posts[0][1]["writeControl"] == {"requiredRevisionId": "rev1"}
    s.code = 403
    with pytest.raises(gdocs.DocError, match="ruby@x.iam.gserviceaccount.com"):
        g.fill("DOC", VALUES, PROSPECTS, "d")


# ------------------------------------------------------------ extraction
class FakeLLM:
    def __init__(self, payload): self.payload, self.messages = payload, self
    def create(self, **k):
        class R: pass
        r = R(); c = R(); c.text = "```json\n" + json.dumps(self.payload) + "\n```"; r.content = [c]; return r


def test_extract_validates_llm_output():
    llm = FakeLLM({"events": [
        {"type": "prospect", "prop": "HG", "name": " Maria  L ", "source": "Zillow", "contact": "Walk-in",
         "unit_toured": "a103"},
        {"type": "bogus"}, {"type": "notice", "prop": "XX"}, {"type": "goal", "occupancy_pct": "95%"},
        {"type": "application", "prop": "P88", "status": "weird", "name": "Ben"}]})
    ev = dar_extract.extract("x", llm, date(2026, 12, 4))
    assert [e["type"] for e in ev] == ["prospect", "goal", "application"]
    assert ev[0]["source"] == "Zillow" and ev[0]["contact"] == "walk_in" and ev[0]["unit_toured"] == "A103" and ev[0]["toured"] is True
    assert ev[0]["name"] == "Maria L" and ev[2]["status"] == "pending"
    assert dar_extract.extract("x", None) == []


# ------------------------------------------------------------ end to end through Ruby
class FakeDocs:
    client_email = "ruby@x"
    def __init__(self): self.calls = []
    def url(self, i): return f"https://docs/{i}"
    def fill(self, doc_id, values, prospects, date_text):
        self.calls.append((doc_id, values, prospects, date_text)); return gdocs.Plan([], [])


def make_ruby(tmp_path, llm=None, docs=None):
    s = FakeSlack()
    s.conversations_list = lambda **k: {"channels": [{"name": n, "id": "C_" + n} for n in
                                                     ["wins", "ruby-log", "dar-notes"]], "response_metadata": {}}
    return s, Ruby(s, JsonStore(str(tmp_path / "s.json")), llm=llm, roxy_id="U1", docs=docs)


def test_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("DAR_DOC_ID_HG", "DOC_HG")
    docs = FakeDocs()
    llm = FakeLLM({"events": [{"type": "prospect", "prop": "HG", "name": "Maria", "source": "walk_in",
                               "toured": True}]})
    s, r = make_ruby(tmp_path, llm, docs)

    r.handle_upload("Heritage Grove rent roll.csv", ROLL)                 # property from filename
    assert "62.5%" in s.posts[-1]["text"] and r.dar.metrics("HG")["total_units"] == 8

    r.handle_upload("rent roll.csv", ROLL.replace(b"Heritage Grove ", b""))  # property unknown -> asked
    token = next(iter(r.pending))
    assert "Which property" in s.posts[-1]["text"]
    r.clarify_answer(token, "Peak 88")
    assert r.dar.metrics("P88")["total_units"] == 8

    r.dar_log("Maria walked in and toured A103 at HG", {"intent": "dar_update"})
    assert "Logged for your DAR" in s.posts[-1]["text"] and "Prospect Maria" in s.posts[-1]["text"]
    assert any(p["channel"] == "C_dar-notes" for p in s.posts)

    r.dar_draft("HG")
    assert "DAR draft: Heritage Grove" in s.posts[-1]["text"]
    r.dar_write("HG")
    doc_id, values, prospects, date_text = docs.calls[-1]
    assert doc_id == "DOC_HG" and values["new_prospects"] == "1" and prospects[0]["name"] == "Maria"
    assert "https://docs/DOC_HG" in s.posts[-1]["text"]
    assert r.dar.prop("HG")["history"]


def test_write_without_setup_explains(tmp_path, monkeypatch):
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_JSON", raising=False)
    monkeypatch.delenv("DAR_DOC_ID_P88", raising=False)
    s, r = make_ruby(tmp_path)
    r.dar_write("P88")
    assert "GOOGLE_SERVICE_ACCOUNT_JSON" in s.posts[-1]["text"] and "DAR_DOC_ID_P88" in s.posts[-1]["text"]


def test_unclear_property_is_asked(tmp_path):
    llm = FakeLLM({"events": [{"type": "notice", "unit": "A102"}]})
    s, r = make_ruby(tmp_path, llm)
    r.dar_log("notice on A102", {"intent": "dar_update"})
    assert "Which property" in s.posts[-1]["text"] and not r.dar.prop("HG")["events"]
    r.clarify_answer(next(iter(r.pending)), "Heritage Grove")
    assert r.dar.prop("HG")["events"][0]["unit"] == "A102"
    r.undo(next(iter(r.dar.undos)))
    assert not r.dar.prop("HG")["events"]


def test_labels_split_across_formatting_runs_and_emoji():
    """Docs stores '**New Leases** ***(today)*****:**' as 3 runs; indices count UTF-16 units."""
    runs = ["New Leases ", "(today)", ":", "  \U0001F600old\n"]
    pos, els = 1, []
    for r in runs:
        n = sum(len(c.encode("utf-16-le")) // 2 for c in r)
        els.append({"startIndex": pos, "endIndex": pos + n, "textRun": {"content": r}}); pos += n
    doc = {"body": {"content": [{"startIndex": 1, "endIndex": pos, "paragraph": {"elements": els}}]}}
    plan = gdocs.plan_fill(doc, {"new_leases_today": "4"}, None, "d")
    del_r = plan.requests[0]["deleteContentRange"]["range"]
    ins = plan.requests[1]["insertText"]
    assert del_r["startIndex"] == 1 + len("New Leases (today):")
    assert del_r["endIndex"] == pos - 1                       # up to, not including, the final newline
    assert ins["text"] == " 4"


def test_router_path_logs_and_drafts(tmp_path):
    class Router:
        """Answers the intent router and the DAR extractor differently, like the real model would."""
        messages = None
        def __init__(self): self.messages = self
        def create(self, **k):
            class R: pass
            r, c = R(), R()
            if "Extract ONLY facts" in k["system"] or "Reply with ONLY JSON: {\"events\"" in k["system"]:
                c.text = json.dumps({"events": [{"type": "notice", "prop": "HG", "unit": "A102"}]})
            else:
                c.text = json.dumps({"intent": "dar_update", "confidence": 0.9, "prop": "HG"})
            r.content = [c]; return r
    s, r = make_ruby(tmp_path, Router())
    r.handle_upload("HG rent roll.csv", ROLL)
    r.handle_dm("A102 gave notice today")
    assert "Notice A102" in s.posts[-1]["text"]
    assert r.dar.metrics("HG")["on_notice"] == 3
    r.handle_dm("draft dar")                                   # local quick intent, no model needed
    assert any("DAR draft: Heritage Grove" in p["text"] for p in s.posts)
    r.handle_dm("numbers")
    assert "Delinquent: 2 unit(s)" in s.posts[-1]["text"]


# ------------------------------------------------------------ Roxy's real example (HG DAR, 12/02/2026)
EXAMPLE_VALUES = {
    "property_name": "Heritage Grove Apartments", "units": "56", "occupancy": "85.7%", "leased": "89.3%",
    "on_notice": "0", "evictions": "4", "availability": "11", "vacant": "5", "rent_ready": "4",
    "rent_ready_note": "* C314 in need of balcony repair, pending bid approval.", "yardi": "Yes.",
    "top_source": "Property Website, Zillow", "new_prospects": "1", "p_email": "", "p_call": "2", "p_sms": "0",
    "p_walkin": "0", "tours": "1", "no_shows": "1", "new_leases_today": "0", "pending_apps": "0",
    "cancelled_apps": "1", "approved_std": "1", "approved_cond": "0", "notices_today": "0", "leases_week": "0",
    "cancels_week": "1", "notices_week": "0", "recommendations": "None at this time."}
EXAMPLE_PROSPECTS = [
    {"name": "Tran Bao Chau Le", "source": "Web", "status": "Cancelled", "move_in": "12/04/2026",
     "floor_plan": "2x1", "unit_toured": "A108",
     "tour_details": "Tran viewed a virtual tour online and started an application for A108 overnight.",
     "objections": "Tran withdrew her application upon realizing that A108 had no in unit washer and dryer."},
    {"name": "Jaelyn King", "source": "Web", "status": "Active", "move_in": "Next year/Flexible",
     "floor_plan": "1x1", "unit_toured": "B112", "tour_details": "Jaelyn is looking for a 1x1 under $1800.",
     "objections": "Jaelyn was disappointed that there was not an in-unit washer and dryer."}]


def test_reproduces_the_example_dar():
    text, _, plan = apply_fill("\n".join(TEMPLATE) + "\n", EXAMPLE_VALUES, EXAMPLE_PROSPECTS, "12/02/2026")
    L = text.split("\n")
    assert plan.missing == []
    assert L[2] == "12/02/2026"
    for want in ["Property Name: Heritage Grove Apartments", "Number of units: 56", "Current Occupancy: 85.7%",
                 "Leased: 89.3%", "On notice: 0", "Evictions: 4", "Availability: 11",
                 "Total # of Vacant Units: 5",
                 "Total # of Rent Ready Units: 4 * C314 in need of balcony repair, pending bid approval.",
                 "Has Yardi been updated to reflect accurate make ready / turn schedule dates: Yes.",
                 "Top Traffic Source: Property Website, Zillow", "Total Tours: 1", "Total No-Shows: 1",
                 "New Leases (today): 0", "Notices Received (today): 0", "New Leases (total this week): 0",
                 "Cancels/Denials (for the current week): 1", "Notices Received (for the current week): 0",
                 "Recommendations for Performance Improvements: None at this time."]:
        assert want in L, want
    assert "New Prospects Today: 1    Email:     Call: 2    SMS: 0    Walk in: 0" in L
    assert "Pending Applications: 0    Cancelled Applications: 1" in L
    assert "Approved Applications (standard deposit): 1    Approved Application (conditional): 0" in L
    assert "Prospect Name: Tran Bao Chau Le    Lead source: Web    Status: Cancelled    " \
           "Move In Timeline: 12/04/2026    Desired Floor Plan: 2x1    Unit Toured: A108" in L
    i = L.index("Tour Details: Tran viewed a virtual tour online and started an application for A108 overnight.")
    assert L[i + 1].startswith("Objections: Tran withdrew") and L[i + 2].startswith("Prospect Name: Jaelyn King")


def apply_fill(text, values, prospects, date_text):
    plan = gdocs.plan_fill(to_doc(text), values, prospects, date_text)
    return apply(text, plan.requests) + (plan,)


def _styles(reqs):
    """(text style, range) of every updateTextStyle request, in order."""
    return [(r["updateTextStyle"]["textStyle"], r["updateTextStyle"]["range"]) for r in reqs
            if "updateTextStyle" in r]


def test_fonts_match_the_example_pdf():
    plan = gdocs.plan_fill(to_doc("\n".join(TEMPLATE) + "\n"), EXAMPLE_VALUES, EXAMPLE_PROSPECTS, "12/02/2026")
    st = _styles(plan.requests)
    light = {"fontFamily": "Roboto", "weight": 300}
    bold = {"fontFamily": "Roboto", "weight": 700}
    assert any(t == {"bold": False, "italic": False, "weightedFontFamily": light} for t, _ in st)   # values
    assert any(t == {"bold": True, "weightedFontFamily": bold} for t, _ in st)                      # labels
    assert any(t == {"italic": True} for t, _ in st)                                               # make-ready note
    # the date has no style in this fake doc, so it falls back to Oswald ExtraLight like the example
    assert any(t.get("weightedFontFamily") == {"fontFamily": "Oswald", "weight": 200} for t, _ in st)


def test_date_keeps_the_font_already_on_it_and_her_own_value_font_wins():
    oswald = {"weightedFontFamily": {"fontFamily": "Oswald", "weight": 300}, "fontSize": {"magnitude": 30, "unit": "PT"}}
    doc = to_doc("\n".join(TEMPLATE) + "\n")
    for el in doc["body"]["content"][1:]:
        r = el["paragraph"]["elements"][0]["textRun"]
        if r["content"].startswith("[date]"):
            r["textStyle"] = oswald
    plan = gdocs.plan_fill(doc, EXAMPLE_VALUES, EXAMPLE_PROSPECTS, "12/02/2026")
    date_style = next(t for t, rg in _styles(plan.requests) if t.get("fontSize"))
    assert date_style == oswald

    # existing value text with its own font: Ruby reuses it
    doc = to_doc("\n".join(TEMPLATE) + "\n")
    for el in doc["body"]["content"][1:]:
        r = el["paragraph"]["elements"][0]["textRun"]
        if r["content"].startswith("Number of units:"):
            r["content"] = "Number of units: 99\n"
            r["textStyle"] = {"weightedFontFamily": {"fontFamily": "Lato", "weight": 400}}
            el["endIndex"] = el["startIndex"] + len(r["content"])
            el["paragraph"]["elements"][0]["endIndex"] = el["endIndex"]
            break
    # (indices after this paragraph are off by the extra text, so just check the plan's styles)
    plan = gdocs.plan_fill(doc, EXAMPLE_VALUES, EXAMPLE_PROSPECTS, "12/02/2026")
    assert any(t.get("weightedFontFamily") == {"fontFamily": "Lato", "weight": 400} for t, _ in _styles(plan.requests))


def test_vacant_means_unoccupied_unleased_and_no_open_application(tmp_path):
    """Roxy's definition. Available = vacant + on notice + still-occupied evictions (each unit once)."""
    b = book(tmp_path)
    b.load_upload("HG", roll(), NOW.replace(hour=8))
    assert b.metrics("HG")["vacant"] == 1 and b.metrics("HG")["vacant_units"] == ["A103"]
    b.add_events([{"type": "application", "prop": "HG", "name": "Maria", "unit": "A103", "status": "pending"}], NOW)
    m = b.metrics("HG")
    assert m["vacant"] == 0 and m["availability"] == 2           # A104 on notice + A107 eviction
    b.add_events([{"type": "application", "prop": "HG", "name": "Maria", "status": "cancelled"}], NOW)
    assert b.metrics("HG")["vacant"] == 1                        # application withdrawn: vacant again
    b.add_events([{"type": "eviction", "prop": "HG", "unit": "A104", "active": True}], NOW)
    assert b.metrics("HG")["availability"] == 1 + 2              # A104 is on notice AND in eviction: counted once


def test_rent_ready_only_counts_roxy_vacant_units_and_open_apps_without_unit_are_flagged(tmp_path):
    b = book(tmp_path)
    b.load_upload("HG", roll(), NOW.replace(hour=8))
    b.add_events([{"type": "rent_ready", "prop": "HG", "unit": "A103", "ready": True},
                  {"type": "rent_ready", "prop": "HG", "unit": "A106", "ready": True},     # leased, not "vacant"
                  {"type": "application", "prop": "HG", "name": "Ben", "status": "pending"}], NOW)
    v, needs, _ = b.dar_values("HG", NOW.date())
    assert v["vacant"] == "1" and v["rent_ready"] == "1"
    assert any("Ben" in n and "unit number" in n for n in needs)


def test_unit_with_approved_application_is_never_available(tmp_path):
    b = book(tmp_path)
    b.load_upload("HG", roll(), NOW.replace(hour=8))
    assert b.metrics("HG")["availability"] == 3                  # A103 vacant, A104 notice, A107 eviction
    b.add_events([{"type": "application", "prop": "HG", "name": "Ana", "unit": "A104",
                   "status": "approved_standard"}], NOW)         # on-notice unit gets an approved applicant
    assert b.metrics("HG")["availability"] == 2
    b.add_events([{"type": "application", "prop": "HG", "name": "Cal", "unit": "A103",
                   "status": "approved_conditional"}], NOW)      # vacant unit gets an approved applicant
    m = b.metrics("HG")
    assert m["availability"] == 1 and m["vacant"] == 0           # only the eviction unit A107 is left
