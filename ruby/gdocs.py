"""Fill Roxy's Daily Activity Report Google Doc in place.

The template has bold labels followed by blanks ("Property Name: ", "Total Tours: " ...), not
placeholders. We find each label, replace only the text after it (up to the next label on the same
line, or the end of the line) and leave every other character and all formatting alone. Because the
old value is replaced, running it again tomorrow just overwrites yesterday.

`plan_fill` is pure (document JSON in, API requests out) so it is fully testable without Google.
`GoogleDocs` is a thin REST client on a service account (scope: documents only).
"""
from __future__ import annotations
import json, os, re
from dataclasses import dataclass, field
from typing import Optional

DOCS_API = "https://docs.googleapis.com/v1/documents"
SCOPES = ["https://www.googleapis.com/auth/documents"]

# field key -> label spellings as they appear in the template (first is canonical)
FIELDS: dict[str, list[str]] = {
    "property_name": ["Property Name:"],
    "units": ["Number of units:"],
    "occupancy": ["Current Occupancy:"],
    "leased": ["Leased:"],
    "on_notice": ["On notice:"],
    "evictions": ["Evictions:"],
    "availability": ["Availability:"],
    "vacant": ["Total # of Vacant Units:"],
    "rent_ready": ["Total # of Rent Ready Units:"],
    "yardi": ["Has Yardi been updated to reflect accurate make ready / turn schedule dates:"],
    "top_source": ["Top Traffic Source:"],
    "new_prospects": ["New Prospects Today:"],
    "p_email": ["Email:"],
    "p_call": ["Call:"],
    "p_sms": ["SMS:"],
    "p_walkin": ["Walk in:"],
    "tours": ["Total Tours:"],
    "new_leases_today": ["New Leases (today):"],
    "pending_apps": ["Pending Applications:"],
    "cancelled_apps": ["Cancelled Applications:"],
    "approved_std": ["Approved Applications (standard deposit):"],
    "approved_cond": ["Approved Application (conditional):", "Approved Applications (conditional):"],
    "notices_today": ["Notices Received (today):"],
    "leases_week": ["New Leases (total this week):"],
    "cancels_week": ["Cancels/Denials (for the current week):"],
    "notices_week": ["Notices Received (for the current week):"],
    "tour_details": ["Tour Details:"],
    "objections": ["Objections:"],
    "recommendations": ["Recommendations for Performance Improvements:"],
}
PROSPECT_LABELS = ["Prospect Name:", "Lead source:", "Status:", "Move In Timeline:", "Desired Floor Plan:",
                   "Unit Toured:"]
PROSPECT_KEYS = ["name", "source", "status", "move_in", "floor_plan", "unit_toured"]
TITLE = "daily activity report"


class DocError(Exception):
    """Message is safe to show to Roxy."""


def _rx(label: str) -> re.Pattern:
    toks = [re.escape(t) for t in label.split()]
    return re.compile(r"(?<![A-Za-z])" + r"\s*".join(toks), re.I)


_PATTERNS = [(key, lab, _rx(lab)) for key, labs in FIELDS.items() for lab in labs]
_PROSPECT_RX = [_rx(l) for l in PROSPECT_LABELS]


def u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


@dataclass
class Para:
    text: str            # full paragraph text including trailing "\n"
    idx: list[int]       # doc index of each character, plus one past the end
    start: int
    end: int


def paragraphs(doc: dict) -> list[Para]:
    out: list[Para] = []

    def walk(content):
        for el in content:
            if "paragraph" in el:
                chars: list[str] = []
                idx: list[int] = []
                for run in el["paragraph"].get("elements", []):
                    tr = run.get("textRun")
                    if not tr:
                        continue
                    pos = run["startIndex"]
                    for ch in tr["content"]:
                        chars.append(ch)
                        idx.append(pos)
                        pos += u16(ch)
                if chars:
                    idx.append(idx[-1] + u16(chars[-1]))
                    out.append(Para("".join(chars), idx, el["startIndex"], el["endIndex"]))
            elif "table" in el:
                for row in el["table"].get("tableRows", []):
                    for cell in row.get("tableCells", []):
                        walk(cell.get("content", []))

    walk(doc.get("body", {}).get("content", []))
    return out


@dataclass
class Edit:
    start: int
    end: int
    text: str
    bold: list[tuple[int, int]] = field(default_factory=list)   # ranges (relative, utf-16) to bold


@dataclass
class Plan:
    requests: list[dict]
    missing: list[str]                 # labels we looked for and could not find


def _matches(text: str) -> list[tuple[int, int, str]]:
    """Non-overlapping label hits in a paragraph, longest label wins: (start, end, key)."""
    hits = []
    for key, _lab, rx in _PATTERNS:
        for m in rx.finditer(text):
            hits.append((m.start(), m.end(), key))
    hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
    chosen: list[tuple[int, int, str]] = []
    for h in hits:
        if chosen and h[0] < chosen[-1][1]:
            continue
        chosen.append(h)
    return chosen


def _is_prospect_row(text: str) -> bool:
    return bool(_PROSPECT_RX[0].match(text.lstrip()))


def plan_fill(doc: dict, values: dict[str, str], prospects: list[dict], date_text: str) -> Plan:
    paras = paragraphs(doc)
    edits: list[Edit] = []
    found: set[str] = set()

    # --- date line: first non-empty paragraph after the title
    for i, p in enumerate(paras):
        if p.text.strip().lower() == TITLE:
            for q in paras[i + 1:]:
                if q.text.strip():
                    edits.append(Edit(q.idx[0], q.idx[len(q.text) - 1], date_text))
                    found.add("date")
                    break
            break

    # --- prospect rows (one paragraph per prospect, rebuilt every time)
    rows_idx = [i for i, p in enumerate(paras) if _is_prospect_row(p.text)]
    if rows_idx:
        found.add("prospects")
        first, last = paras[rows_idx[0]], paras[rows_idx[-1]]
        lines, bold = [], []
        for r in (prospects or [{}]):
            line, pos = "", 0
            for k, (lab, key) in enumerate(zip(PROSPECT_LABELS, PROSPECT_KEYS)):
                bold.append((u16("\n".join(lines)) + (1 if lines else 0) + u16(line), u16(lab)))
                line += lab + " " + str(r.get(key) or "") + ("    " if k < len(PROSPECT_KEYS) - 1 else "")
            lines.append(line)
        text = "\n".join(lines)
        e = Edit(first.idx[0], last.idx[len(last.text) - 1], text)
        e.bold = [(s, s + n) for s, n in bold]
        edits.append(e)

    # --- single-line fields
    skip = {id(paras[i]) for i in rows_idx}
    for p in paras:
        if id(p) in skip or p.text.strip().lower() == TITLE:
            continue
        hits = _matches(p.text)
        for n, (s, e_, key) in enumerate(hits):
            found.add(key)
            nxt = hits[n + 1][0] if n + 1 < len(hits) else len(p.text) - 1     # keep the paragraph's "\n"
            val = (values.get(key) or "").replace("\n", " ").strip()
            body = (" " + val if val else " ") + ("    " if n + 1 < len(hits) else "")
            edits.append(Edit(p.idx[e_], p.idx[nxt], body))

    # --- turn edits into requests, bottom of the document first so earlier indices stay valid
    reqs: list[dict] = []
    for e in sorted(edits, key=lambda e: e.start, reverse=True):
        if e.end > e.start:
            reqs.append({"deleteContentRange": {"range": {"startIndex": e.start, "endIndex": e.end}}})
        if e.text:
            reqs.append({"insertText": {"location": {"index": e.start}, "text": e.text}})
            reqs.append({"updateTextStyle": {
                "range": {"startIndex": e.start, "endIndex": e.start + u16(e.text)},
                "textStyle": {"bold": False, "italic": False}, "fields": "bold,italic"}})
            for s, t in e.bold:
                reqs.append({"updateTextStyle": {
                    "range": {"startIndex": e.start + s, "endIndex": e.start + t},
                    "textStyle": {"bold": True}, "fields": "bold"}})
    expected = {"date", *FIELDS}
    if prospects is not None:
        expected.add("prospects")
    missing = sorted(k for k in expected - found)
    return Plan(reqs, missing)


# ---------------------------------------------------------------- client
class GoogleDocs:
    def __init__(self, session, client_email: str = ""):
        self.session, self.client_email = session, client_email

    @classmethod
    def from_env(cls) -> Optional["GoogleDocs"]:
        raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        if not raw:
            return None
        try:
            info = json.loads(raw)
        except json.JSONDecodeError as e:
            raise DocError("GOOGLE_SERVICE_ACCOUNT_JSON isn't valid JSON. Paste the whole key file, "
                           "from the first { to the last }.") from e
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        return cls(AuthorizedSession(creds), info.get("client_email", ""))

    @staticmethod
    def url(doc_id: str) -> str:
        return f"https://docs.google.com/document/d/{doc_id}/edit"

    def _check(self, r, doc_id: str):
        if r.status_code in (403, 404):
            who = f" with {self.client_email}" if self.client_email else " with Ruby's Google service account"
            raise DocError(f"I can't open that Google Doc. Share it{who} as an Editor, "
                           "and check the doc ID is right.")
        if r.status_code >= 400:
            raise DocError(f"Google said no ({r.status_code}): {r.text[:200]}")
        return r.json()

    def get(self, doc_id: str) -> dict:
        return self._check(self.session.get(f"{DOCS_API}/{doc_id}"), doc_id)

    def batch_update(self, doc_id: str, requests: list[dict], revision: Optional[str] = None) -> dict:
        body: dict = {"requests": requests}
        if revision:
            body["writeControl"] = {"requiredRevisionId": revision}
        return self._check(self.session.post(f"{DOCS_API}/{doc_id}:batchUpdate", json=body), doc_id)

    def fill(self, doc_id: str, values: dict, prospects: list[dict], date_text: str) -> Plan:
        for attempt in range(2):                      # retry once if someone edited the doc meanwhile
            doc = self.get(doc_id)
            plan = plan_fill(doc, values, prospects, date_text)
            if "date" in plan.missing and len(plan.missing) > 25:
                raise DocError("That doesn't look like the DAR template. I couldn't find the labels.")
            try:
                self.batch_update(doc_id, plan.requests, doc.get("revisionId"))
                return plan
            except DocError as e:
                if attempt == 0 and "400" in str(e):
                    continue
                raise
        return plan
