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

## How the numbers work
- The latest rent roll is the source of truth. Notes with a unit number (notice, lease, move-in/out, eviction)
  adjust the unit table on top of it until the next upload. A fresh upload replaces everything.
- Occupancy = occupied / total units. Leased % = (occupied - notices not yet re-leased + vacant-leased) / total.
- Availability = vacant not leased + notices not re-leased. Vacancy loss = market rent of vacant units (monthly).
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
