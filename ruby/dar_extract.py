"""Turn one of Roxy's messy notes into structured DAR events (tours, applications, notices, ...).

Claude does the reading; this module validates what comes back so a bad answer can never write
junk into the DAR. Events with an unclear property come back with prop=None and Ruby asks.
"""
from __future__ import annotations
import json, logging, re
from datetime import date
from typing import Optional

from .config import MODEL
from .dar import EVENT_TYPES, CONTACTS, APP_STATUSES, OVERRIDABLE

log = logging.getLogger("ruby.dar_extract")

SYSTEM = """You read Roxy's notes for her Daily Activity Report (DAR). Two properties: HG = Heritage Grove,
P88 = Peak 88. Extract ONLY facts she actually states. Never invent names, units, numbers or details.
Reply with ONLY JSON: {"events": [ ... ]}. Each event has "type" and "prop" ("HG", "P88" or null if unclear), plus:
- prospect: name (full name as given), source (LEAD SOURCE, free text: "Web", "Zillow", "Apartments.com",
  "Referral"...), contact (HOW they reached us: email|call|sms|walk_in, or "" if not said), floor_plan (write bed x bath
  like "2x1" or "1x1" when she gives bedrooms/baths, else her words), move_in (her timeline, e.g. "12/04/2026" or
  "Next year/Flexible"), status (one word or two: "Active", "Cancelled", "Applied"...), toured (bool), no_show (bool: they
  were scheduled and did not come), unit_toured, tour_details, objections
    tour_details = a short factual paragraph, in Roxy's voice (first person where she uses it, e.g. "I told her ..."),
    keeping every fact she gave (budget, timeline, why moving, what they liked) and adding NOTHING.
    objections = one or two sentences on why they hesitated or withdrew, only if she said so; else "".
- contact: contact (email|call|sms|walk_in), count   (inquiries with no details, e.g. "two calls")
- application: name, unit, status (pending|approved_standard|approved_conditional|cancelled|denied)
- lease: name, unit            (a NEW lease signed)
- notice: unit                 (a resident gave notice to vacate)
- move_in: unit   move_out: unit
- rent_ready: unit, ready (bool), text   (turn finished or not; text = why not, e.g. "in need of balcony repair,
  pending bid approval")
- yardi: updated (bool)             (Yardi make ready dates updated or not)
- goal: occupancy_pct (number)      (an occupancy goal)
- eviction: unit, active (bool)
- top_source: text                  (she states today's top traffic source(s))
- set_field: field (one of %s), value   (she states the number for today's DAR outright, e.g. "availability is 11")
- no_traffic: (she says there was no traffic today)
- note: text   (anything for the DAR that fits nothing above)
Rules: unit numbers uppercase exactly as written. "walk in" = walk_in; "texted" = sms; "called" = call;
"emailed" = email. If she says toured/showed/saw a unit, toured=true. Resident rule: no dollar balances.
If a message has nothing for the DAR, return {"events": []}.""" % ", ".join(OVERRIDABLE)


def _clean_str(v) -> str:
    return re.sub(r"\s+", " ", str(v)).strip() if v not in (None, "") else ""


def normalize_event(raw: dict) -> Optional[dict]:
    t = _clean_str(raw.get("type")).lower()
    if t not in EVENT_TYPES:
        return None
    prop = raw.get("prop")
    e: dict = {"type": t, "prop": prop if prop in ("HG", "P88") else None}
    if t == "prospect":
        contact = _clean_str(raw.get("contact")).lower().replace(" ", "_").replace("-", "_")
        e.update(name=_clean_str(raw.get("name")), source=_clean_str(raw.get("source")),
                 contact=contact if contact in CONTACTS else "",
                 floor_plan=_clean_str(raw.get("floor_plan")), move_in=_clean_str(raw.get("move_in")),
                 status=_clean_str(raw.get("status")), toured=bool(raw.get("toured")),
                 no_show=bool(raw.get("no_show")),
                 unit_toured=_clean_str(raw.get("unit_toured")).upper(),
                 tour_details=_clean_str(raw.get("tour_details")), objections=_clean_str(raw.get("objections")))
        if e["unit_toured"] and not e["no_show"]:
            e["toured"] = True
    elif t == "contact":
        c = _clean_str(raw.get("contact")).lower().replace(" ", "_").replace("-", "_")
        if c not in CONTACTS:
            return None
        try:
            n = int(raw.get("count", 1))
        except (TypeError, ValueError):
            n = 1
        e.update(contact=c, count=max(n, 1))
    elif t == "top_source":
        e["text"] = _clean_str(raw.get("text"))
        if not e["text"]:
            return None
    elif t == "set_field":
        e.update(field=_clean_str(raw.get("field")), value=_clean_str(raw.get("value")))
        if e["field"] not in OVERRIDABLE or not e["value"]:
            return None
    elif t == "application":
        st = _clean_str(raw.get("status")).lower()
        e.update(name=_clean_str(raw.get("name")), unit=_clean_str(raw.get("unit")).upper(),
                 status=st if st in APP_STATUSES else "pending")
        if not e["name"] and not e["unit"]:
            return None
    elif t in ("lease", "notice", "move_in", "move_out", "eviction", "rent_ready"):
        e["unit"] = _clean_str(raw.get("unit")).upper()
        if t == "lease":
            e["name"] = _clean_str(raw.get("name"))
        if not e["unit"] and t != "lease":
            return None
        if t == "rent_ready":
            e["ready"] = raw.get("ready", True) is not False
            e["text"] = _clean_str(raw.get("text"))
        if t == "eviction":
            e["active"] = raw.get("active", True) is not False
    elif t == "yardi":
        e["updated"] = raw.get("updated", True) is not False
    elif t == "goal":
        try:
            e["occupancy_pct"] = float(str(raw.get("occupancy_pct")).strip("% "))
        except ValueError:
            return None
        if not 0 < e["occupancy_pct"] <= 100:
            return None
    elif t == "note":
        e["text"] = _clean_str(raw.get("text"))
        if not e["text"]:
            return None
    return e


def extract(text: str, llm, today: Optional[date] = None) -> list[dict]:
    """[] when nothing for the DAR was found (or Claude is unavailable)."""
    if llm is None or not text.strip():
        return []
    try:
        resp = llm.messages.create(
            model=MODEL, max_tokens=1500, system=SYSTEM + f"\nToday is {(today or date.today()).isoformat()}.",
            messages=[{"role": "user", "content": text}])
        raw = resp.content[0].text
        data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    except Exception:
        log.exception("dar extraction failed")
        return []
    out = [e for e in (normalize_event(r) for r in data.get("events", []) if isinstance(r, dict)) if e]
    return out
