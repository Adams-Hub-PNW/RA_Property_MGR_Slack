"""Turn one of Roxy's messy notes into structured DAR events (tours, applications, notices, ...).

Claude does the reading; this module validates what comes back so a bad answer can never write
junk into the DAR. Events with an unclear property come back with prop=None and Ruby asks.
"""
from __future__ import annotations
import json, logging, re
from datetime import date
from typing import Optional

from .config import MODEL
from .dar import EVENT_TYPES, SOURCES, APP_STATUSES

log = logging.getLogger("ruby.dar_extract")

SYSTEM = """You read Roxy's notes for her Daily Activity Report (DAR). Two properties: HG = Heritage Grove,
P88 = Peak 88. Extract ONLY facts she actually states. Never invent names, units or numbers.
Reply with ONLY JSON: {"events": [ ... ]}. Each event has "type" and "prop" ("HG", "P88" or null if unclear), plus:
- prospect: name, source (email|call|sms|walk_in|other), floor_plan, move_in (timeline, e.g. "March"),
  status (short, e.g. "Toured, deciding"), toured (bool), unit_toured, tour_details, objections
- application: name, unit, status (pending|approved_standard|approved_conditional|cancelled|denied)
- lease: name, unit            (a NEW lease signed)
- notice: unit                 (a resident gave notice to vacate)
- move_in: unit   move_out: unit
- rent_ready: unit, ready (bool)    (turn finished / not finished)
- yardi: updated (bool)             (Yardi make ready dates updated or not)
- goal: occupancy_pct (number)      (an occupancy goal)
- eviction: unit, active (bool)
- no_traffic: (she says there was no traffic today)
- note: text   (anything for the DAR that fits nothing above)
Rules: unit numbers uppercase exactly as written. Names: first name, plus last initial if given.
"walk in", "walked in" = walk_in; "texted" = sms; "called" = call; "emailed" = email.
If she says toured/showed/saw a unit, toured=true. Resident rule: no dollar balances anywhere.
If a message has nothing for the DAR, return {"events": []}."""


def _clean_str(v) -> str:
    return re.sub(r"\s+", " ", str(v)).strip() if v not in (None, "") else ""


def normalize_event(raw: dict) -> Optional[dict]:
    t = _clean_str(raw.get("type")).lower()
    if t not in EVENT_TYPES:
        return None
    prop = raw.get("prop")
    e: dict = {"type": t, "prop": prop if prop in ("HG", "P88") else None}
    if t == "prospect":
        src = _clean_str(raw.get("source")).lower().replace(" ", "_").replace("-", "_")
        e.update(name=_clean_str(raw.get("name")), source=src if src in SOURCES else "other",
                 floor_plan=_clean_str(raw.get("floor_plan")), move_in=_clean_str(raw.get("move_in")),
                 status=_clean_str(raw.get("status")), toured=bool(raw.get("toured")),
                 unit_toured=_clean_str(raw.get("unit_toured")).upper(),
                 tour_details=_clean_str(raw.get("tour_details")), objections=_clean_str(raw.get("objections")))
        if e["unit_toured"]:
            e["toured"] = True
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
