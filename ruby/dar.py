"""Daily Activity Report data: one book per property, kept in Ruby's state file.

Truth model (so numbers stay accurate between uploads):
  base unit table  = the latest rent roll Roxy uploaded (the source of truth)
  + events         = notices, leases, move-ins/outs, tours, applications she tells Ruby about
Everything shown is *derived* by replaying events over the base, so Undo is just deleting an event
and a fresh rent roll simply replaces the base. Resident names are never stored, only unit facts.
"""
from __future__ import annotations
import copy, re, uuid
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Optional

from .rentroll import ParsedFile, compute_metrics

PROPS = {"HG": "Heritage Grove", "P88": "Peak 88"}
# Property Name line as it appears on the DAR (Roxy's example reads "Heritage Grove Apartments")
DOC_NAMES = {"HG": "Heritage Grove Apartments", "P88": "Peak 88 Apartments"}
CONTACTS = ("email", "call", "sms", "walk_in")          # how a prospect reached us (the Email/Call/SMS/Walk in counts)
APP_STATUSES = ("pending", "approved_standard", "approved_conditional", "cancelled", "denied")
EVENT_TYPES = ("prospect", "contact", "application", "lease", "notice", "move_in", "move_out", "rent_ready",
               "yardi", "goal", "eviction", "no_traffic", "top_source", "set_field", "note")
# DAR fields Roxy may state outright for today (they win over anything Ruby computed)
OVERRIDABLE = ("units", "occupancy", "leased", "on_notice", "evictions", "availability", "vacant", "rent_ready",
               "top_source", "tours", "no_shows")


def detect_prop(*texts: str) -> Optional[str]:
    """HG / P88 if exactly one property is named in the text, else None."""
    t = " ".join(texts).lower()
    hg = bool(re.search(r"heritage|\bhg\b", t))
    p88 = bool(re.search(r"peak|\bp[- ]?88\b", t))
    return "HG" if hg and not p88 else "P88" if p88 and not hg else None


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _blank_prop() -> dict:
    return {"base": {}, "base_ts": None, "base_rent_ready": [], "plans": {}, "goal": None,
            "events": [], "history": {}, "uploads": {}}


def describe_event(e: dict) -> str:
    t = e["type"]
    unit = f" {e['unit']}" if e.get("unit") else ""
    name = e.get("name") or ""
    if t == "prospect":
        bits = [e.get("source") or "", (e.get("contact") or "").replace("_", " "), e.get("floor_plan") or "",
                "no-show" if e.get("no_show") else
                ("toured" + (f" {e['unit_toured']}" if e.get("unit_toured") else "") if e.get("toured") else "")]
        return f"Prospect {name or '(no name)'}" + (" (" + ", ".join(b for b in bits if b) + ")" if any(bits) else "")
    if t == "contact":
        return f"{e.get('count', 1)} {(e.get('contact') or '').replace('_', ' ')} contact(s)"
    if t == "top_source":
        return f"Top traffic source: {e.get('text')}"
    if t == "set_field":
        return f"{e.get('field')} = {e.get('value')} (today's DAR)"
    if t == "application":
        return f"Application {name or unit.strip()}: {e.get('status', 'pending').replace('_', ' ')}"
    if t == "lease":
        return f"New lease{unit}" + (f" ({name})" if name else "")
    if t == "notice":
        return f"Notice{unit}"
    if t == "move_in":
        return f"Move-in{unit}"
    if t == "move_out":
        return f"Move-out{unit}"
    if t == "rent_ready":
        return f"Unit{unit} " + ("rent ready" if e.get("ready", True) else "not rent ready"
                                 + (f": {e['text']}" if e.get("text") else ""))
    if t == "yardi":
        return "Yardi " + ("updated" if e.get("updated", True) else "NOT updated")
    if t == "goal":
        return f"Occupancy goal {e.get('occupancy_pct')}%"
    if t == "eviction":
        return f"Eviction{unit}" + ("" if e.get("active", True) else " cleared")
    if t == "no_traffic":
        return "No traffic today"
    return "Note: " + (e.get("text") or "")[:60]


class DarBook:
    def __init__(self, store):
        self.store = store
        self.root = store.state.setdefault("dar", {})
        self.undos = store.state.setdefault("dar_undo", {})

    # ------------------------------------------------------------ plumbing
    def prop(self, code: str) -> dict:
        p = self.root.setdefault(code, _blank_prop())
        for k, v in _blank_prop().items():
            p.setdefault(k, v)
        return p

    def _save(self):
        self.store.save()

    # ------------------------------------------------------------ uploads
    def load_upload(self, code: str, parsed: ParsedFile, now: datetime) -> dict:
        p = self.prop(code)
        if parsed.kind == "rent_roll":
            # keep rent-ready flags for units that are still vacant
            ready = self.rent_ready_units(code, now) if p["base"] else set(p["base_rent_ready"])
            p["base"] = {u["unit"]: u for u in parsed.units}
            p["base_ts"] = now.isoformat()
            p["base_rent_ready"] = sorted(r for r in ready
                                          if p["base"].get(r, {}).get("status") in ("vacant", "vacant_leased"))
            p["uploads"]["rent_roll"] = {"at": now.isoformat(), "file": parsed.filename}
            if p["plans"]:
                self._fill_from_pricing(p)
        else:
            if parsed.plans:
                p["plans"].update(parsed.plans)
            for u in parsed.units:              # unit-level pricing fills gaps only
                cur = p["base"].get(u["unit"])
                if cur is not None:
                    for k in ("plan", "sqft", "market"):
                        if cur.get(k) in (None, "") and u.get(k) not in (None, ""):
                            cur[k] = u[k]
                else:
                    p.setdefault("pricing_units", {})[u["unit"]] = {k: u.get(k) for k in ("plan", "sqft", "market")}
            if p["base"]:
                self._fill_from_pricing(p)
            p["uploads"]["pricing"] = {"at": now.isoformat(), "file": parsed.filename}
        self._save()
        return self.metrics(code, now)

    def _fill_from_pricing(self, p: dict):
        pu = p.get("pricing_units", {})
        for unit, rec in p["base"].items():
            extra = pu.get(unit)
            if extra:
                for k in ("plan", "sqft", "market"):
                    if rec.get(k) in (None, "") and extra.get(k) not in (None, ""):
                        rec[k] = extra[k]

    # ------------------------------------------------------------ events
    def add_events(self, events: list[dict], now: datetime) -> str:
        """Store events, return an undo id."""
        ids = []
        for e in events:
            e = dict(e)
            e["id"] = uuid.uuid4().hex[:8]
            e["ts"] = now.isoformat()
            e.setdefault("date", now.date().isoformat())
            self.prop(e["prop"])["events"].append(e)
            if e["type"] == "goal" and e.get("occupancy_pct") is not None:
                self.prop(e["prop"])["goal"] = float(e["occupancy_pct"])
            ids.append((e["prop"], e["id"]))
        uid = uuid.uuid4().hex[:8]
        self.undos[uid] = {"ids": ids, "expires": (now + timedelta(hours=24)).isoformat()}
        self._save()
        return uid

    def undo(self, uid: str, now: Optional[datetime] = None) -> bool:
        rec = self.undos.pop(uid, None)
        if not rec:
            return False
        now = now or datetime.now()
        if datetime.fromisoformat(rec["expires"]).replace(tzinfo=None) < now.replace(tzinfo=None):
            self._save()
            return False
        for code, eid in rec["ids"]:
            p = self.prop(code)
            gone = [e for e in p["events"] if e["id"] == eid]
            p["events"] = [e for e in p["events"] if e["id"] != eid]
            if any(e["type"] == "goal" for e in gone):
                goals = [e for e in p["events"] if e["type"] == "goal"]
                p["goal"] = float(goals[-1]["occupancy_pct"]) if goals else None
        self._save()
        return True

    def events_on(self, code: str, d: date, types: tuple = ()) -> list[dict]:
        return [e for e in self.prop(code)["events"]
                if e.get("date") == d.isoformat() and (not types or e["type"] in types)]

    def events_between(self, code: str, start: date, end: date, types: tuple = ()) -> list[dict]:
        return [e for e in self.prop(code)["events"]
                if start.isoformat() <= e.get("date", "") <= end.isoformat() and (not types or e["type"] in types)]

    # ------------------------------------------------------------ derived state
    def unit_table(self, code: str) -> tuple[dict, list[str]]:
        """Base rent roll + events since it was uploaded. -> (units, warnings)."""
        p = self.prop(code)
        units = copy.deepcopy(p["base"])
        warnings: list[str] = []
        base_ts = p["base_ts"] or ""
        for e in sorted(p["events"], key=lambda e: e["ts"]):
            if e["ts"] <= base_ts:
                continue
            t, unit = e["type"], (e.get("unit") or "").upper()
            if t not in ("notice", "move_out", "move_in", "lease", "eviction") or not unit:
                continue
            rec = units.get(unit)
            if rec is None:
                warnings.append(f"Unit {unit} isn't on the rent roll, so '{describe_event(e)}' wasn't applied.")
                continue
            st = rec["status"]
            if t == "notice" and st == "occupied":
                rec["status"] = "notice"
            elif t == "move_out" and st in ("occupied", "notice", "notice_leased"):
                rec["status"] = "vacant_leased" if st == "notice_leased" else "vacant"
                rec["balance"], rec["eviction"] = 0.0, False
            elif t == "move_in" and st in ("vacant", "vacant_leased"):
                rec["status"] = "occupied"
            elif t == "lease":
                if st == "vacant":
                    rec["status"] = "vacant_leased"
                elif st == "notice":
                    rec["status"] = "notice_leased"
            elif t == "eviction":
                rec["eviction"] = bool(e.get("active", True))
        return units, warnings

    def rent_ready_units(self, code: str, now: Optional[datetime] = None) -> set[str]:
        p = self.prop(code)
        ready = set(p["base_rent_ready"])
        for e in sorted(p["events"], key=lambda e: e["ts"]):
            if e["type"] == "rent_ready" and e.get("unit"):
                (ready.add if e.get("ready", True) else ready.discard)(e["unit"].upper())
            elif e["type"] == "move_in" and e.get("unit"):
                ready.discard(e["unit"].upper())
        units, _ = self.unit_table(code) if p["base"] else ({}, [])
        return {u for u in ready if units.get(u, {}).get("status", "vacant") in ("vacant", "vacant_leased")}

    def make_ready_notes(self, code: str) -> str:
        """'* C314 in need of balcony repair, pending bid approval.' for vacant units that aren't ready."""
        ready = self.rent_ready_units(code)
        vacant = set(self.metrics(code)["vacant_units"])
        latest: dict[str, str] = {}
        for e in sorted(self.prop(code)["events"], key=lambda e: e["ts"]):
            if e["type"] == "rent_ready" and e.get("unit"):
                u = e["unit"].upper()
                if e.get("ready", True):
                    latest.pop(u, None)
                elif e.get("text"):
                    latest[u] = e["text"].strip().rstrip(".")
        notes = [f"{u} {t}" for u, t in latest.items() if u not in ready and u in vacant]
        return ("* " + "; ".join(notes) + ".") if notes else ""

    def applications(self, code: str) -> list[dict]:
        """Application records, rebuilt from events (matched on unit, else on name)."""
        apps: list[dict] = []
        for e in sorted(self.prop(code)["events"], key=lambda e: e["ts"]):
            if e["type"] not in ("application", "lease"):
                continue
            unit = (e.get("unit") or "").upper()
            name = (e.get("name") or "").strip().lower()
            match = next((a for a in reversed(apps)
                          if (unit and a["unit"] == unit) or (name and a["name"] == name)), None)
            if e["type"] == "lease":
                if match and match["status"].startswith("approved"):
                    match["status"], match["updated"] = "leased", e["date"]
                continue
            status = e.get("status", "pending")
            if match and match["status"] not in ("leased",):
                match.update(status=status, updated=e["date"], unit=unit or match["unit"])
            else:
                apps.append({"name": name, "unit": unit, "status": status, "updated": e["date"]})
        return apps

    # ------------------------------------------------------------ numbers
    def metrics(self, code: str, now: Optional[datetime] = None) -> dict:
        p = self.prop(code)
        units, warnings = self.unit_table(code)
        open_apps = [a for a in self.applications(code)
                     if a["status"] in ("pending", "approved_standard", "approved_conditional")]
        m = compute_metrics(units, p["plans"], frozenset(a["unit"] for a in open_apps if a["unit"]),
                            frozenset(a["unit"] for a in open_apps if a["unit"] and a["status"].startswith("approved")))
        m["warnings"] = warnings
        m["apps_without_unit"] = [a["name"].title() or "an applicant" for a in open_apps if not a["unit"]]
        m["has_roll"] = bool(p["base"])
        m["goal"] = p["goal"]
        if p["goal"] and m["total_units"]:
            need = -(-int(p["goal"] * m["total_units"]) // 100)         # ceil(goal% of units)
            m["goal_gap_units"] = max(need - m["occupied"], 0)
        else:
            m["goal_gap_units"] = None
        ru = (p["uploads"].get("rent_roll") or {}).get("at")
        m["roll_date"] = ru[:10] if ru else None
        m["rent_ready"] = len(self.rent_ready_units(code) & set(m["vacant_units"]))
        return m

    def snapshot(self, code: str, today: date):
        m = self.metrics(code)
        keep = ("occupancy_pct", "leased_pct", "occupied", "on_notice", "delinquent_total", "delinquent_units",
                "vacancy_loss")
        self.prop(code)["history"][today.isoformat()] = {k: m.get(k) for k in keep}
        self._save()

    def previous_snapshot(self, code: str, today: date) -> Optional[dict]:
        h = self.prop(code)["history"]
        days = sorted(d for d in h if d < today.isoformat())
        return h[days[-1]] if days else None

    # ------------------------------------------------------------ DAR field values
    def dar_values(self, code: str, today: date, recommendations: str = "") -> tuple[dict, list[str], dict]:
        """-> (field values keyed like gdocs.FIELDS, things still needed from Roxy, extras for the preview)."""
        m = self.metrics(code)
        needs: list[str] = []
        today_iso = today.isoformat()
        wk0 = week_start(today)
        ev_today = self.events_on(code, today)
        prospects = [e for e in ev_today if e["type"] == "prospect"]

        v: dict[str, str] = {"property_name": DOC_NAMES[code]}
        if m["has_roll"]:
            v.update(units=str(m["total_units"]), occupancy=f"{m['occupancy_pct']}%", leased=f"{m['leased_pct']}%",
                     on_notice=str(m["on_notice"]), evictions=str(m["evictions"]),
                     availability=str(m["availability"]), vacant=str(m["vacant"]),
                     rent_ready=str(m["rent_ready"]))
            note = self.make_ready_notes(code)
            if note:
                v["rent_ready_note"] = note
            if m["roll_date"] and m["roll_date"] < today_iso:
                needs.append(f"The rent roll is from {m['roll_date']}. Upload today's for exact occupancy.")
            if m["apps_without_unit"]:
                needs.append("Open application(s) with no unit number (" + ", ".join(m["apps_without_unit"])
                             + "): tell me the unit so Vacant isn't overstated.")
        else:
            needs.append("No rent roll yet. Upload it and I'll fill the occupancy numbers.")

        yardi = [e for e in ev_today if e["type"] == "yardi"]
        v["yardi"] = ("Yes." if yardi[-1].get("updated", True) else "No.") if yardi else ""
        if not yardi:
            needs.append("Has Yardi been updated with make ready / turn dates? (Yes or No)")

        # how they reached us (counts) vs where they came from (lead source, free text)
        contacts = Counter(e.get("contact") for e in prospects if e.get("contact") in CONTACTS)
        for e in ev_today:
            if e["type"] == "contact" and e.get("contact") in CONTACTS:
                contacts[e["contact"]] += int(e.get("count", 1))
        for key, c in (("p_email", "email"), ("p_call", "call"), ("p_sms", "sms"), ("p_walkin", "walk_in")):
            v[key] = str(contacts.get(c, 0))
        v["new_prospects"] = str(len(prospects))
        src = Counter(e["source"] for e in prospects if e.get("source"))
        top = [t for e in ev_today if e["type"] == "top_source" for t in [e.get("text")]]
        if top:
            v["top_source"] = top[-1]
        elif src:
            best = max(src.values())
            v["top_source"] = ", ".join(s_ for s_, n in src.items() if n == best)
        else:
            v["top_source"] = ""
        v["tours"] = str(sum(1 for e in prospects if e.get("toured") and not e.get("no_show")))
        v["no_shows"] = str(sum(1 for e in prospects if e.get("no_show")))
        v["new_leases_today"] = str(len(self.events_on(code, today, ("lease",))))
        apps = self.applications(code)
        cnt = lambda st: sum(1 for a in apps if a["status"] == st)
        v["pending_apps"] = str(cnt("pending"))
        v["cancelled_apps"] = str(sum(1 for a in apps if a["status"] in ("cancelled", "denied")
                                      and a["updated"] == today_iso))
        v["approved_std"] = str(cnt("approved_standard"))
        v["approved_cond"] = str(cnt("approved_conditional"))
        v["notices_today"] = str(len(self.events_on(code, today, ("notice",))))
        v["leases_week"] = str(len(self.events_between(code, wk0, today, ("lease",))))
        v["cancels_week"] = str(sum(1 for a in apps if a["status"] in ("cancelled", "denied")
                                    and wk0.isoformat() <= a["updated"] <= today_iso))
        v["notices_week"] = str(len(self.events_between(code, wk0, today, ("notice",))))
        v["recommendations"] = recommendations or self.rule_recommendations(code, today) or "None at this time."
        for e in ev_today:                       # her stated numbers win for today's DAR
            if e["type"] == "set_field" and e.get("field") in OVERRIDABLE:
                v[e["field"]] = str(e["value"])
        if not ev_today:
            needs.append("I have no notes for today, so traffic reads 0. Tell me if that's wrong, "
                         "or say 'no traffic' to confirm.")
        rows = [{"name": e.get("name") or "", "source": e.get("source") or "", "status": e.get("status") or "",
                 "move_in": e.get("move_in") or "", "floor_plan": e.get("floor_plan") or "",
                 "unit_toured": e.get("unit_toured") or "", "tour_details": e.get("tour_details") or "",
                 "objections": e.get("objections") or ""}
                for e in prospects
                if not e.get("no_show") and (e.get("toured") or e.get("unit_toured") or e.get("tour_details")
                                              or e.get("status") or e.get("objections"))]
        return v, needs, {"prospects": rows, "metrics": m}

    def rule_recommendations(self, code: str, today: date) -> str:
        """Plain, factual fallback when Claude isn't available. Uses only numbers Ruby actually has."""
        m = self.metrics(code)
        out = []
        if m["has_roll"]:
            if m["goal"] and m["goal_gap_units"]:
                out.append(f"Occupancy is {m['occupancy_pct']}% against a {m['goal']:g}% goal: "
                           f"{m['goal_gap_units']} more move-in(s) needed to hit it.")
            if m["vacant"] - m["rent_ready"] > 0:
                out.append(f"{m['vacant'] - m['rent_ready']} vacant unit(s) are not rent ready yet; "
                           "prioritise those turns.")
            if m["delinquent_units"]:
                out.append(f"{m['delinquent_units']} unit(s) carry a balance; keep the collection cycle on schedule.")
            if m["notice_unrented"]:
                out.append(f"{m['notice_unrented']} notice unit(s) are not re-leased; start marketing them.")
        return " ".join(out)
