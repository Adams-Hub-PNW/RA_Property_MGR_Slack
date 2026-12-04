"""Read a rent roll or a units-and-pricing sheet (CSV / XLSX) into plain unit records.

No resident names are kept: only unit-level facts (status, rent, balance). Anything the reader
could not understand is returned as a warning so Ruby can tell Roxy instead of guessing.
"""
from __future__ import annotations
import csv, io, re
from dataclasses import dataclass, field
from typing import Optional


class ParseError(Exception):
    """Message is safe to show to Roxy."""


# canonical field -> accepted header spellings (lowercase, punctuation stripped)
ALIASES = {
    "unit": ["unit", "unit #", "unit no", "unit number", "unit id", "apt", "apartment", "apt #"],
    "plan": ["unit type", "floorplan", "floor plan", "plan", "type", "floor plan name", "fp"],
    "sqft": ["sq ft", "sqft", "square feet", "square footage", "sf", "unit sqft", "area"],
    "resident": ["resident", "tenant", "name", "resident name", "lease name", "primary resident"],
    "status": ["status", "unit status", "lease status", "occupancy status", "occupancy", "unit/lease status"],
    "market": ["market rent", "market", "mkt rent", "market rate", "advertised rent", "base rent", "list price",
               "price", "rent (market)", "asking rent"],
    "rent": ["lease rent", "rent", "actual rent", "current rent", "contract rent", "monthly rent", "in place rent"],
    "balance": ["balance", "total owed", "past due", "amount due", "current balance", "delinquent",
                "total balance", "balance due", "outstanding", "ar balance"],
    "units": ["units", "unit count", "# units", "number of units", "total units"],
}
RENT_ROLL_SIGNALS = {"resident", "status", "balance", "rent"}


def _norm(h) -> str:
    return re.sub(r"[^a-z0-9#/ ]", "", str(h or "").lower().replace("_", " ")).strip()


def _money(v) -> Optional[float]:
    if v is None:
        return None
    s = str(v).strip()
    if s in ("", "-", "--", "n/a", "N/A"):
        return None
    neg = s.startswith("(") and s.endswith(")") or s.startswith("-")
    s = re.sub(r"[^0-9.]", "", s)
    if not s or s == ".":
        return None
    try:
        n = float(s)
    except ValueError:
        return None
    return -n if neg else n


def _int(v) -> Optional[int]:
    m = _money(v)
    return int(m) if m is not None else None


@dataclass
class ParsedFile:
    kind: str                                   # "rent_roll" | "pricing"
    units: list[dict] = field(default_factory=list)   # unit-level rows
    plans: dict = field(default_factory=dict)         # plan-level price list (no unit numbers)
    warnings: list[str] = field(default_factory=list)
    header_text: str = ""                        # first rows, for property detection
    filename: str = ""


# ---------------------------------------------------------------- reading raw tables
def read_table(filename: str, data: bytes) -> list[list[str]]:
    name = filename.lower()
    if name.endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = max(wb.worksheets, key=lambda w: (w.max_row or 0))
        return [["" if c is None else str(c) for c in row] for row in ws.iter_rows(values_only=True)]
    if name.endswith((".csv", ".txt", ".tsv")):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
        dialect = csv.excel_tab if name.endswith(".tsv") else csv.excel
        return [row for row in csv.reader(io.StringIO(text), dialect)]
    if name.endswith(".pdf"):
        raise ParseError("I can't read PDFs yet. In Yardi, export the report to Excel (or CSV) and upload that.")
    if name.endswith(".xls"):
        raise ParseError("That's the old .xls format. Open it and Save As .xlsx (or .csv), then upload again.")
    raise ParseError("I can read Excel (.xlsx) and CSV files. Export the report that way and upload again.")


def _find_header(rows: list[list[str]]) -> tuple[int, dict]:
    """First row (in the top 25) that looks like a header: has a unit column plus 1+ other known column."""
    for i, row in enumerate(rows[:25]):
        cols: dict[str, int] = {}
        for j, cell in enumerate(row):
            h = _norm(cell)
            if not h:
                continue
            for key, names in ALIASES.items():
                if h in names and key not in cols:
                    cols[key] = j
                    break
        if "unit" in cols and len(cols) >= 2:
            return i, cols
        if "plan" in cols and "market" in cols and "unit" not in cols:   # plan-level price list
            return i, cols
    raise ParseError("I couldn't find the column headings. I look for a 'Unit' column plus things like "
                     "Status, Market Rent, Balance. Is this the right report?")


# ---------------------------------------------------------------- status vocabulary
_NEG = ("not leased", "unleased", "un-leased", "unrented", "not rented", "not-leased", "not pre", "available")


def norm_status(raw: str, resident: str) -> tuple[str, bool, bool]:
    """-> (status, eviction_flag, understood).
    status: occupied | notice | notice_leased | vacant | vacant_leased | nonrev"""
    s = (raw or "").strip().lower()
    res = (resident or "").strip().lower()
    evict = "evict" in s
    if not s:
        if not res or res.startswith("vacant"):
            return "vacant", False, True
        return "occupied", False, True
    if any(w in s for w in ("model", "down", "admin", "non-rev", "non rev", "office")):
        return "nonrev", False, True
    neg = any(w in s for w in _NEG)
    leased_word = ("leased" in s or "rented" in s or "preleased" in s or "pre-leased" in s) and not neg
    if "vacant" in s:
        return ("vacant_leased" if leased_word else "vacant"), False, True
    if "ntv" in s or "notice" in s:
        return ("notice_leased" if leased_word else "notice"), evict, True
    if any(w in s for w in ("occupied", "current", "renew", "month", "mtm", "evict", "pending", "future")):
        return "occupied", evict, True
    # unrecognised word: fall back on whether anyone lives there
    return ("occupied" if res and not res.startswith("vacant") else "vacant"), evict, False


# ---------------------------------------------------------------- parsing
def parse_file(filename: str, data: bytes) -> ParsedFile:
    rows = read_table(filename, data)
    if not rows:
        raise ParseError("That file looks empty.")
    hi, cols = _find_header(rows)
    header_text = " ".join(" ".join(r) for r in rows[:hi + 1])
    body = rows[hi + 1:]
    signals = RENT_ROLL_SIGNALS & set(cols)
    low = filename.lower()
    if "pric" in low and "roll" not in low:
        kind = "pricing"
    elif "roll" in low:
        kind = "rent_roll"
    else:
        kind = "rent_roll" if ({"resident", "status", "balance"} & set(cols)) else "pricing"
    out = ParsedFile(kind=kind, header_text=header_text, filename=filename)

    def cell(row, key):
        j = cols.get(key)
        return row[j].strip() if j is not None and j < len(row) and row[j] is not None else ""

    if "unit" not in cols:                       # plan-level price list
        for row in body:
            plan = cell(row, "plan")
            if not plan:
                continue
            out.plans[plan] = {"market": _money(cell(row, "market")), "sqft": _int(cell(row, "sqft")),
                               "count": _int(cell(row, "units"))}
        if not out.plans:
            raise ParseError("I found the headings but no floor plans under them.")
        out.kind = "pricing"
        return out

    seen: set[str] = set()
    unknown: set[str] = set()
    dupes = 0
    for row in body:
        unit = cell(row, "unit")
        if not unit or re.match(r"^(total|grand|summary|subtotal)", unit.lower()):
            continue
        key = unit.upper()
        if key in seen:                          # charge-code / second-occupant lines
            dupes += 1
            continue
        seen.add(key)
        rec = {"unit": key, "plan": cell(row, "plan"), "sqft": _int(cell(row, "sqft")),
               "market": _money(cell(row, "market")), "rent": _money(cell(row, "rent")),
               "balance": _money(cell(row, "balance")) or 0.0, "status": "occupied", "eviction": False}
        if kind == "rent_roll":
            st, ev, known = norm_status(cell(row, "status"), cell(row, "resident"))
            rec["status"], rec["eviction"] = st, ev
            if not known:
                unknown.add(cell(row, "status"))
            if st in ("vacant", "vacant_leased", "nonrev"):
                rec["balance"] = 0.0 if st != "nonrev" else rec["balance"]
        out.units.append(rec)
    if not out.units:
        raise ParseError("I found the headings but no unit rows under them.")
    if dupes:
        out.warnings.append(f"Skipped {dupes} extra line(s) for units already listed (charge lines or co-residents). "
                            "Only the first line per unit is used.")
    if unknown:
        out.warnings.append("I wasn't sure what these statuses mean, so I treated them by whether someone lives there: "
                            + ", ".join(sorted(f"'{u}'" for u in unknown if u)) + ".")
    if kind == "rent_roll" and "status" not in cols and "resident" not in cols:
        out.warnings.append("No Status or Resident column, so I can't tell occupied from vacant. "
                            "Is this the rent roll?")
    return out


# ---------------------------------------------------------------- metrics
def compute_metrics(units: dict[str, dict], plans: Optional[dict] = None,
                    app_units: frozenset = frozenset(), approved_units: frozenset = frozenset()) -> dict:
    """units: unit -> record; app_units: units holding an open (pending/approved) application;
    approved_units: the approved subset (an approved unit is never Available).
    Returns every number the DAR and Roxy's tracking need.

    Roxy's definitions: Vacant = not occupied, not leased, no open application.
    Available = vacant + occupied-on-notice + occupied-in-eviction (a unit that is both counts once);
    pre-leased units (vacant-leased, or on notice but already re-leased) are never Available."""
    plans = plans or {}
    total = len(units)
    c = {"occupied": 0, "notice": 0, "notice_leased": 0, "vacant": 0, "vacant_leased": 0, "nonrev": 0}
    gpr = vacancy_loss = loss_to_lease = in_place = 0.0
    delinq_units = 0
    delinq_total = 0.0
    evictions = 0
    vacant_units: set[str] = set()
    leaving: set[str] = set()            # occupied units that are on notice or in eviction
    for key, u in units.items():
        st = u.get("status", "occupied")
        c[st] = c.get(st, 0) + 1
        market = u.get("market")
        if market is None:
            market = (plans.get(u.get("plan") or "") or {}).get("market")
        market = market or 0.0
        gpr += market
        if st in ("vacant", "vacant_leased"):
            vacancy_loss += market
        elif st in ("occupied", "notice", "notice_leased"):
            rent = u.get("rent")
            if rent:
                in_place += rent
                loss_to_lease += max(market - rent, 0.0)
            if (u.get("balance") or 0) > 0:
                delinq_units += 1
                delinq_total += u["balance"]
        if st == "vacant" and key not in app_units:
            vacant_units.add(key)
        if u.get("eviction"):
            evictions += 1
            if st in ("occupied", "notice"):
                leaving.add(key)
        if st == "notice":                  # on notice and not yet re-leased; pre-leased units never count
            leaving.add(key)
        if key in approved_units:
            leaving.discard(key)
    occupied = c["occupied"] + c["notice"] + c["notice_leased"]
    vacant_physical = c["vacant"] + c["vacant_leased"]
    notice_unrented = c["notice"]
    leased = occupied - notice_unrented + c["vacant_leased"]
    pct = lambda n: round(100.0 * n / total, 1) if total else None
    return {
        "total_units": total, "occupied": occupied, "vacant": len(vacant_units),
        "vacant_units": sorted(vacant_units), "vacant_physical": vacant_physical, "nonrev": c["nonrev"],
        "on_notice": c["notice"] + c["notice_leased"], "notice_unrented": notice_unrented,
        "vacant_leased": c["vacant_leased"], "vacant_unleased": c["vacant"],
        "leased_units": leased, "occupancy_pct": pct(occupied), "leased_pct": pct(leased),
        "availability": len(vacant_units) + len(leaving),
        "evictions": evictions,
        "delinquent_units": delinq_units, "delinquent_total": round(delinq_total, 2),
        "delinquent_pct_of_rent": round(100.0 * delinq_total / in_place, 1) if in_place else None,
        "gross_potential_rent": round(gpr, 2), "vacancy_loss": round(vacancy_loss, 2),
        "vacancy_loss_pct": round(100.0 * vacancy_loss / gpr, 1) if gpr else None,
        "loss_to_lease": round(loss_to_lease, 2),
    }
