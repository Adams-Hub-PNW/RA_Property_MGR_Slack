# DAR in Google Docs

Ruby keeps Roxy's tracking numbers and fills one working Google Doc per property each day.
She drafts; nothing is written to a doc until Roxy taps **Write to Google Doc**.

## Setup (once)
1. Google Cloud: enable the Google Docs API, create a service account, download its JSON key.
2. Make two working docs from the DAR template, one per property (Drive: File > Make a copy).
   Share **each** with the service account's email as **Editor**.
   (A service account has no Drive storage, so Ruby edits these docs; she can't create new copies.)
3. Railway variables:
   - `GOOGLE_SERVICE_ACCOUNT_JSON`: the whole key file
   - `DAR_DOC_ID_HG`, `DAR_DOC_ID_P88`: the ID between `/d/` and `/edit` in each doc's URL
     (`DAR_DOC_ID` still works as an alias for Heritage Grove)
4. Deploy this branch. Re-uploading a file or saying "draft DAR" needs no restart.

## Daily use (all in the Ruby DM)
- **Upload** the rent roll or units-and-pricing sheet (Excel or CSV from Yardi). Ruby reads it, replies with the
  numbers she computed, and says which property and file type she thought it was. She asks if she can't tell.
- **Send notes** as you go: tours, prospects, applications, notices, leases, move-ins/outs, "A103 is rent ready",
  "Yardi is updated", "evictions: A107", "occupancy goal 95% at Heritage Grove". She echoes what she logged, with Undo.
- **"numbers"**: occupancy, leased %, goal gap, delinquency, vacancy loss, rent ready.
- **"draft DAR"** (or the 4:00 PM button): a preview per property, with anything still missing listed.
  **Write to Google Doc** fills the doc. **Redraft** rebuilds it after you add notes.

## How the DAR is filled (matches the 12/02/2026 example)
- Date line `MM/DD/YYYY`, keeping the font already on it (Oswald ExtraLight in your template).
- Labels Roboto Bold, values Roboto Light, notes Roboto Light Italic. If a value in the doc already has a font
  (say you retyped one by hand), Ruby copies that font instead. Override with `DAR_VALUE_FONT` / `DAR_VALUE_WEIGHT`.
- Property Name reads "Heritage Grove Apartments" / "Peak 88 Apartments" (`DOC_NAMES` in `ruby/dar.py`).
- Rent Ready shows the count plus an italic note for vacant units that aren't ready
  ("* C314 in need of balcony repair, pending bid approval.") from your notes.
- Email / Call / SMS / Walk in count **how people reached you**. Lead source is free text (Web, Zillow).
  Say "two calls" with no details and Ruby counts them without making a prospect row.
- Each prospect who toured, applied or has details gets a block: the row, **Tour Details**, **Objections**,
  written from your notes in your voice with nothing added. No-shows only count under Total No-Shows.
- Top Traffic Source is the most common lead source today (ties are both listed), or whatever you tell her.
- "Total No-Shows:" is optional. If a copy of the template doesn't have that line, Ruby skips it.
- You can state any number outright for today ("availability is 11", "vacant 5") and it wins over her math.

## How the numbers work
- The latest rent roll is the source of truth. Notes with a unit number (notice, lease, move-in/out, eviction)
  adjust the unit table on top of it until the next upload. A fresh upload replaces everything.
- Occupancy = occupied / total units. Leased % = (occupied - notices not yet re-leased + vacant-leased) / total.
- **Vacant** = not occupied, not leased, and no open (pending or approved) application on the unit.
- **Availability** = Vacant + occupied units on notice + occupied units in eviction (a unit that is both counts once). Pre-leased units never count: not vacant-leased units, not
  on-notice units that are already re-leased, and not any unit with an approved application.
- **Rent ready** counts only units that are Vacant. Vacancy loss = market rent of every unoccupied unit, monthly.
- Delinquency = units with a balance > $0 on the rent roll. Dollar totals appear only in the DM, never in channels.
- Applications: Pending and Approved (standard / conditional) are the ones **open right now**; a new lease for the
  same unit or name closes an approved application. Cancelled is **today's**. Weekly counts run Monday to today.
- Rent ready counts only units that are currently vacant. A unit stops counting when it's occupied.
- Resident names are never stored; the unit table holds unit-level facts only.

## What Ruby will not do
- Guess. A blank (Yardi yes/no, a stale rent roll, traffic with no notes) is listed under "Still needed".
- Read PDFs or .xls. Export from Yardi as .xlsx or .csv.
- Pull from Yardi directly. Delinquency and occupancy refresh when you upload.

State lives in `RUBY_STATE_PATH` on the Railway volume. If the volume is lost, re-upload the rent roll.
