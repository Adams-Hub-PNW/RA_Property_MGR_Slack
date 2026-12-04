"""Ruby's behavior, independent of Bolt wiring so it can be tested with a fake Slack client."""
from __future__ import annotations
import logging, uuid
from datetime import datetime, timedelta
from typing import Optional

from . import messages as M, quiet, followup, top3 as t3, rentroll, dar_extract
from .config import TZ, ROXY_USER_ID, OVERWHELM_PAUSE_MIN, REACTIONS, EMOJI_KEY, MODEL, dar_doc_id
from .dar import DarBook, PROPS, describe_event, detect_prop
from .gdocs import GoogleDocs, DocError
from .intent import route
from .store import JsonStore

log = logging.getLogger("ruby.core")

CHANNEL_FOR_INTENT = {"make_ready": "make-ready-vendors", "email_triage": "inbox-emails",
                      "renewal_call": "residents", "move_out": "residents", "move_in": "residents",
                      "daily_note": "dar-notes", "task_done": "wins", "supply": "supplies",
                      "calendar_event": "make-ready-vendors"}


class Ruby:
    def __init__(self, slack, store: JsonStore, llm=None, roxy_id: str = ROXY_USER_ID, docs=None):
        self.slack, self.store, self.llm, self.roxy_id = slack, store, llm, roxy_id
        self.dar = DarBook(store)
        self._docs, self._docs_tried, self._docs_error = docs, docs is not None, ""
        self.pending: dict[str, dict] = {}       # confirmation token -> proposal
        self._dm_channel: Optional[str] = store.state.get("last_dm_channel")
        self._channel_ids: dict[str, str] = {}

    # ------------------------------------------------------------ plumbing
    def dm_channel(self) -> str:
        if not self._dm_channel:
            r = self.slack.conversations_open(users=self.roxy_id)
            self._dm_channel = r["channel"]["id"]
            self.store.state["last_dm_channel"] = self._dm_channel
            self.store.save()
        return self._dm_channel

    def channel_id(self, name: str) -> Optional[str]:
        if name not in self._channel_ids:
            cursor = None
            while True:
                r = self.slack.conversations_list(types="public_channel", limit=200, cursor=cursor)
                for c in r["channels"]:
                    self._channel_ids[c["name"]] = c["id"]
                cursor = (r.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
        return self._channel_ids.get(name)

    def say(self, text: str, blocks: Optional[list] = None, thread_ts: Optional[str] = None):
        """Reply in the DM. Replies to Roxy always go out, any hour."""
        return self.slack.chat_postMessage(channel=self.dm_channel(), text=text,
                                           blocks=blocks or None, thread_ts=thread_ts)

    def initiate(self, text: str, blocks: Optional[list] = None, urgent_kind: Optional[str] = None,
                 now: Optional[datetime] = None) -> bool:
        """Ruby-initiated DM. Passes the quiet-hours gate or is dropped (caller may retry later)."""
        if not quiet.may_send(urgent_kind, self.store.pause_until(), now):
            log.info("gated: %s", text[:40])
            return False
        self.say(text, blocks)
        return True

    def post_channel(self, name: str, text: str, item=None, blocks: Optional[list] = None):
        """One message per item, edited in place when it already exists."""
        cid = self.channel_id(name)
        if not cid:
            log.warning("channel #%s missing; run setup_workspace", name)
            return None
        if item is not None and item.slack_ts and item.channel == cid:
            self.slack.chat_update(channel=cid, ts=item.slack_ts, text=text, blocks=blocks or None)
            return item.slack_ts
        r = self.slack.chat_postMessage(channel=cid, text=text, blocks=blocks or None)
        if item is not None:
            self.store.update(item.id, slack_ts=r["ts"], channel=cid)
        return r["ts"]

    def log_audit(self, line: str):
        try:
            self.post_channel("ruby-log", line)
        except Exception:
            log.exception("audit log failed")

    # ------------------------------------------------------------ incoming DM
    def handle_dm(self, text: str):
        out = route(text, client=self.llm)
        intent = out.get("intent")

        if intent == "overwhelmed":
            return self.overwhelm()
        if intent == "dar_draft":
            return self.dar_draft()
        if intent == "dar_numbers":
            return self.dar_numbers()
        if intent == "dar_update":
            return self.dar_log(text, out)
        if intent == "brain_dump":
            return self.say("Ready. Send everything in one go, in any order. Voice or text.")
        if intent == "quiet":
            return self.quiet(out.get("minutes", 60))
        if intent == "query":
            return self.send_week() if out.get("title") == "week" else self.send_top3()
        if intent == "chitchat":
            return self.say(out.get("title") or "I'm here.")
        if out.get("question") and out.get("confidence", 1) < 0.6:
            token = uuid.uuid4().hex[:8]
            self.pending[token] = {"kind": "clarify", "text": text, "out": out}
            t, b = M.question(out["question"], out.get("options") or ["Save as to-do", "Cancel"], token)
            return self.say(t, b)
        return self.propose(out, text)

    def propose(self, out: dict, original: str):
        token = uuid.uuid4().hex[:8]
        chan = CHANNEL_FOR_INTENT.get(out.get("intent"), None)
        prop = out.get("prop") or "Both"
        title = out.get("title") or original.strip()[:120]
        summary = f"I'll add this" + (f" to #{chan}" if chan else " to your list") + f":\n[{prop}] {title}"
        if out.get("assumed"):
            summary += f"\nI assumed: {out['assumed']}"
        self.pending[token] = {"kind": "create", "out": out, "title": title, "prop": prop, "chan": chan}
        t, b = M.confirmation(summary, token)
        return self.say(t, b)

    # ------------------------------------------------------------ confirmations
    def approve(self, token: str):
        p = self.pending.pop(token, None)
        if not p:
            return self.say("That one already went through or expired.")
        if p["kind"] == "clarify":
            return self.handle_dm(p["text"])
        out = p["out"]
        due = None
        if out.get("due"):
            try:
                due = datetime.fromisoformat(out["due"])
            except ValueError:
                pass
        urgent = out.get("urgent")
        item = self.store.add(title=p["title"], prop=p["prop"], due=due,
                              urgent_kind="marked_urgent" if urgent else None, source="slack_dm")
        if p["chan"]:
            self.post_channel(p["chan"], f"[{item.prop}] {item.title}", item)
        self.log_audit(f"Created: [{item.prop}] {item.title}")
        undo = self.store.register_undo([item.id])
        t, b = M.filed(f"Saved. [{item.prop}] {item.title}", undo)
        return self.say(t, b)

    def cancel(self, token: str):
        self.pending.pop(token, None)
        return self.say("Cancelled. Nothing saved.")

    def clarify_answer(self, token: str, answer: str):
        p = self.pending.pop(token, None)
        if not p:
            return self.say("That question already closed.")
        if answer in ("Cancel",):
            return self.say("Okay, left it alone.")
        if p["kind"] == "dar_prop":
            code = {"Peak 88": "P88", "Heritage Grove": "HG"}.get(answer)
            if not code:
                return self.say("Okay, left it alone.")
            for e in p["events"]:
                e["prop"] = e["prop"] or code
            return self._dar_store(p["events"], p["text"])
        if p["kind"] == "upload_prop":
            code = {"Peak 88": "P88", "Heritage Grove": "HG"}.get(answer)
            return self._ingest(code, p["parsed"]) if code else self.say("Okay, left it alone.")
        out = dict(p["out"])
        prop_map = {"Peak 88": "P88", "Heritage Grove": "HG", "Both": "Both"}
        if answer in prop_map:
            out["prop"] = prop_map[answer]
        out.pop("question", None)
        return self.propose(out, p["text"])

    def undo(self, uid: str):
        ok = self.dar.undo(uid, datetime.now(TZ)) or self.store.do_undo(uid)
        return self.say("Undone." if ok else "I can't undo that one anymore (24 hour window).")

    # ------------------------------------------------------------ item actions (buttons + emoji)
    def act(self, item_id: str, action: str, now: Optional[datetime] = None) -> str:
        now = now or datetime.now(TZ)
        item = self.store.items.get(item_id)
        if not item:
            return "Couldn't find that item."
        tomorrow = (now + timedelta(days=1 if now.weekday() < 4 else 7 - now.weekday())).replace(
            hour=7, minute=0, second=0, microsecond=0)
        upd: dict
        msg: str
        if action == "done":
            upd, msg = {"status": "Done", "starred": False}, "Done."
        elif action == "tomorrow":
            upd, msg = {"snoozed_until": tomorrow, "due": tomorrow}, "Moved to tomorrow's 7:00 list."
        elif action == "later":
            upd, msg = {}, "I'll bring it back at the next check-in."
        elif action == "pin":
            upd, msg = {"pinned": True}, "Pinned to your next Top 3."
        elif action == "urgent":
            upd, msg = {"urgent_kind": "marked_urgent"}, "Marked urgent."
        elif action == "skip":
            upd, msg = {"status": "Skipped"}, "Skipped. Not counted as missed."
        elif action == "in_progress":
            upd, msg = {"status": "In Progress"}, "In progress. I'll leave it until the next check-in."
        elif action == "next_week":
            nxt = (now + timedelta(days=7 - now.weekday())).replace(hour=7, minute=0, second=0, microsecond=0)
            upd, msg = {"snoozed_until": nxt, "due": nxt}, "Moved to next Monday."
        elif action == "notion":
            return item.notion_url or "Notion link not available yet."
        else:
            return "Not sure what to do with that."
        self.store.update(item_id, **upd)
        if action == "done":
            self.post_channel("wins", f"Done: [{item.prop}] {item.title}")
        if item.channel and item.slack_ts:
            label = {"done": "✓ Done", "skip": "Skipped"}.get(action)
            if label:
                try:
                    self.slack.chat_update(channel=item.channel, ts=item.slack_ts,
                                           text=f"{label} · [{item.prop}] {item.title}")
                except Exception:
                    log.exception("edit-in-place failed")
        self.log_audit(f"{action}: [{item.prop}] {item.title}")
        return msg

    def on_reaction(self, emoji: str, message_text: str):
        """React on a Ruby message. Match by item title shown in the text."""
        action = REACTIONS.get(emoji)
        if not action:
            return
        for item in self.store.items.values():
            if item.title and item.title in message_text:
                return self.say(self.act(item.id, action))

    # ------------------------------------------------------------ scheduled beats
    def send_top3(self):
        t, b = M.morning(self.store.open_items())
        return self.say(t, b)

    def send_week(self):
        t, b = M.show_all(self.store.open_items())
        return self.say(t, b)

    def morning(self, now=None):
        t, b = M.morning(self.store.open_items())
        return self.initiate(t, b, now=now)

    def checkin(self, label: str, now=None):
        items = self.store.open_items()
        t, b = M.checkin(items, label)
        sent = self.initiate(t, b, now=now)
        if sent:
            followup.after_checkin(items)
            self.store.save()
        return sent

    def dar_prompt(self, now=None):
        now = now or datetime.now(TZ)
        text = "Anything to add before I draft your DAR?"
        stale = [PROPS[c] for c in PROPS if self.dar.prop(c)["base"]
                 and (self.dar.metrics(c)["roll_date"] or "") < now.date().isoformat()]
        if stale:
            text += f" (The rent roll for {' and '.join(stale)} isn't from today. Upload a fresh one for exact numbers.)"
        return self.initiate(text, [M._sec(text), M._actions(M._btn("Draft it now", "dar_draft"),
                                                              M._btn("Add notes first", "dar_notes"))], now=now)

    def shutdown(self, now=None):
        now = now or datetime.now(TZ)
        items = list(self.store.items.values())
        done = [i for i in items if i.status == "Done" and i.due is not None]
        moved = followup.nightly_rollover(items, now.replace(tzinfo=None))
        self.store.save()
        t, b = M.shutdown(done, moved)
        sent = self.initiate(t, b, now=now)
        if sent:
            self.post_channel("wins", f"Daily wins: {len(done)} done today.")
        return sent

    def friday_recap(self, now=None):
        self.post_channel("wins", "Weekly wins recap. Next week's big deadlines are in Monday's 7:00 list.")

    def stuck_units(self, now=None):
        self.post_channel("make-ready-vendors", "Stuck units check: nothing waiting longer than 3 days.")

    def monthly_7th(self, now=None):
        text = "The delinquency cycle starts today. Paste the unpaid list when you're ready."
        self.post_channel("collections", "Delinquency cycle started.")
        return self.initiate(text, now=now)

    def monthly_inspections(self, now=None):
        self.post_channel("inspections", "Monthly HappyCo, landscape and light inspections: checklist open for both properties.")

    # ------------------------------------------------------------ overwhelm / quiet
    def overwhelm(self, minutes: int = OVERWHELM_PAUSE_MIN, now=None):
        now = now or datetime.now(TZ)
        until = now + timedelta(minutes=minutes)
        self.store.set_pause(until)
        r = t3.rank(self.store.open_items())
        must = next((i for i in r if i.hard_deadline or i.urgent_kind), None) or (r[0] if r else None)
        t, b = M.overwhelm(must, "open it and do just the first part." if must else "",
                           until.strftime("%-I:%M"), max(len(r) - (1 if must else 0), 0))
        return self.say(t, b)

    def quiet(self, minutes: int, now=None):
        now = now or datetime.now(TZ)
        self.store.set_pause(now + timedelta(minutes=minutes))
        return self.say(f"Quiet for {minutes} minutes. I'll hold everything except true urgent items.")

    def move_rest_tomorrow(self, now=None):
        r = t3.rank(self.store.open_items())
        n = 0
        for i in r:
            if i.hard_deadline or i.urgent_kind:
                continue
            self.act(i.id, "tomorrow", now)
            n += 1
        return self.say(f"Moved {n} to tomorrow. This one can't wait; everything else can.")

    # ------------------------------------------------------------ DAR: Google Docs, numbers, notes
    def google_docs(self) -> Optional[GoogleDocs]:
        if not self._docs_tried:
            self._docs_tried = True
            try:
                self._docs = GoogleDocs.from_env()
            except DocError as e:
                log.error("google docs setup: %s", e)
                self._docs_error = str(e)
        return self._docs

    def dar_log(self, text: str, out: dict):
        """A note with DAR facts in it: extract, ask which property if unclear, file with Undo."""
        today = datetime.now(TZ).date()
        events = dar_extract.extract(text, self.llm, today)
        if not events:
            # nothing structured found: keep the old behaviour and file it as a plain daily note
            return self.propose(dict(out, intent="daily_note"), text)
        if any(e["prop"] is None for e in events):
            default = out.get("prop")
            if default in ("HG", "P88"):
                for e in events:
                    e["prop"] = e["prop"] or default
        if any(e["prop"] is None for e in events):
            token = uuid.uuid4().hex[:8]
            self.pending[token] = {"kind": "dar_prop", "events": events, "text": text}
            t, b = M.question("Which property is that for?", ["Heritage Grove", "Peak 88"], token)
            return self.say(t, b)
        return self._dar_store(events, text)

    def _dar_store(self, events: list[dict], text: str):
        now = datetime.now(TZ)
        uid = self.dar.add_events(events, now)
        lines = [f"• {e['prop']}: {describe_event(e)}" for e in events]
        t, b = M.filed("Logged for your DAR:\n" + "\n".join(lines), uid)
        self.post_channel("dar-notes", "\n".join(lines))
        warn = [w for c in {e["prop"] for e in events} for w in self.dar.metrics(c)["warnings"]]
        if warn:
            t += "\n" + "\n".join(warn)
            b = b[:1] + [M._sec("\n".join(warn))] + b[1:]
        return self.say(t, b)

    def dar_numbers(self):
        today = datetime.now(TZ).date().isoformat()
        parts = [M.dar_numbers(c, n, self.dar.metrics(c), today) for c, n in PROPS.items()]
        return self.say("\n\n".join(parts))

    def _recommendations(self, code: str, today) -> str:
        base = self.dar.rule_recommendations(code, today)
        if not self.llm:
            return base
        facts = {k: v for k, v in self.dar.metrics(code).items() if k not in ("warnings",)}
        try:
            r = self.llm.messages.create(
                model=MODEL, max_tokens=300,
                system="Write 2-3 short, practical 'Recommendations for Performance Improvements' for a property "
                       "manager's daily report, in plain first-person-plural voice. Use ONLY the numbers given. "
                       "No dollar balances for individual residents. One paragraph, no bullets, no headings.",
                messages=[{"role": "user", "content": f"Facts: {facts}\nDraft notes: {base}"}])
            return r.content[0].text.strip() or base
        except Exception:
            log.exception("recommendations failed; using rules")
            return base

    def dar_draft(self, only: Optional[str] = None):
        today = datetime.now(TZ).date()
        for code, name in PROPS.items():
            if only and code != only:
                continue
            values, needs, extra = self.dar.dar_values(code, today, self._recommendations(code, today))
            t, b = M.dar_preview(code, name, values, needs, extra["prospects"])
            self.say(t, b)

    def dar_write(self, code: str):
        today = datetime.now(TZ).date()
        name = PROPS.get(code, code)
        doc_id = dar_doc_id(code)
        docs = self.google_docs()
        if docs is None and self._docs_error:
            return self.say(self._docs_error)
        if docs is None or not doc_id:
            missing = []
            if docs is None:
                missing.append("GOOGLE_SERVICE_ACCOUNT_JSON")
            if not doc_id:
                missing.append(f"DAR_DOC_ID_{code}")
            return self.say(f"I can't write the {name} DAR yet: {', '.join(missing)} isn't set in Railway. "
                            "Setup steps are in docs/dar-google-docs.md.")
        values, needs, extra = self.dar.dar_values(code, today, self._recommendations(code, today))
        date_text = today.strftime("%A, %B %-d, %Y")
        try:
            plan = docs.fill(doc_id, values, extra["prospects"], date_text)
        except DocError as e:
            return self.say(str(e))
        except Exception:
            log.exception("google doc write failed")
            return self.say("The Google Doc write failed. Nothing was lost; tap Redraft to try again.")
        self.dar.snapshot(code, today)
        msg = f"Done. The {name} DAR is filled in: {docs.url(doc_id)}"
        if plan.missing:
            msg += ("\nI couldn't find these labels in the doc, so they're blank: "
                    + ", ".join(plan.missing) + ". Did the template change?")
        if needs:
            msg += "\nStill blank or unconfirmed:\n" + "\n".join(f"• {n}" for n in needs)
        self.log_audit(f"DAR written: {name} ({today.isoformat()})")
        self.post_channel("dar-notes", f"DAR for {name} drafted in Google Docs.")
        return self.say(msg)

    # ------------------------------------------------------------ uploads (rent roll / units & pricing)
    def handle_upload(self, filename: str, data: bytes, note: str = ""):
        try:
            parsed = rentroll.parse_file(filename, data)
        except rentroll.ParseError as e:
            return self.say(str(e))
        except Exception:
            log.exception("upload parse failed")
            return self.say("I couldn't read that file. Export it from Yardi as Excel or CSV and try again.")
        code = detect_prop(filename, note, parsed.header_text)
        if code is None:
            token = uuid.uuid4().hex[:8]
            self.pending[token] = {"kind": "upload_prop", "parsed": parsed}
            label = "rent roll" if parsed.kind == "rent_roll" else "units and pricing sheet"
            t, b = M.question(f"I read this as a {label} ({len(parsed.units) or len(parsed.plans)} rows). "
                              "Which property is it for?", ["Heritage Grove", "Peak 88"], token)
            return self.say(t, b)
        return self._ingest(code, parsed)

    def _ingest(self, code: str, parsed):
        now = datetime.now(TZ)
        m = self.dar.load_upload(code, parsed, now)
        name = PROPS[code]
        if parsed.kind == "pricing":
            what = f"{len(parsed.units)} units" if parsed.units else f"{len(parsed.plans)} floor plans"
            msg = f"Got the {name} units and pricing ({what})."
            if not m["has_roll"]:
                msg += " Upload the rent roll too and I'll track occupancy."
        else:
            msg = f"Got the {name} rent roll. Here's how I read it:\n" + M.dar_numbers(
                code, name, m, now.date().isoformat())
            msg += "\nIf any of that looks off, tell me and send the file again."
        if parsed.warnings:
            msg += "\n" + "\n".join(f"⚠ {w}" for w in parsed.warnings)
        self.log_audit(f"Upload: {name} {parsed.kind} ({parsed.filename})")
        self.dar.snapshot(code, now.date())
        return self.say(msg)
