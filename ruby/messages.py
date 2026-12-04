"""Block Kit builders. Shape: one-line headline, <=5 short lines, buttons at bottom.
Tone: calm, "still open" not "overdue", one emoji max, property tag first."""
from __future__ import annotations
from .models import Item
from . import top3 as t3


def _sec(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _btn(label: str, action_id: str, value: str = "", style: str | None = None) -> dict:
    b = {"type": "button", "text": {"type": "plain_text", "text": label}, "action_id": action_id, "value": value or "x"}
    if style:
        b["style"] = style
    return b


def _actions(*btns: dict, block_id: str | None = None) -> dict:
    d = {"type": "actions", "elements": list(btns)}
    if block_id:
        d["block_id"] = block_id
    return d


def line(i: Item) -> str:
    star = "★ " if i.starred else ""
    return f"{star}[{i.prop}] {i.title}"


def reminder_buttons(item_id: str) -> dict:
    return _actions(
        _btn("Done", "item_done", item_id, "primary"),
        _btn("Later today", "item_later", item_id),
        _btn("Tomorrow", "item_tomorrow", item_id),
        {"type": "overflow", "action_id": "item_more", "options": [
            {"text": {"type": "plain_text", "text": t}, "value": f"{v}|{item_id}"}
            for t, v in [("Next week", "next_week"), ("Pick a date", "pick_date"),
                         ("Not needed", "skip"), ("Open in Notion", "notion")]]},
    )


def morning(items: list[Item], calendar: str = "") -> tuple[str, list]:
    top, rest = t3.top3(items)
    if not top:
        text = "Good morning. Nothing is due today."
        return text, [_sec(text), _actions(_btn("Brain dump", "brain_dump"))]
    starred = sum(1 for i in rest if i.starred)
    body = "Good morning. Here's what matters most today:\n" + "\n".join(
        f"{n}. {line(i)}" for n, i in enumerate(top, 1))
    more = f"+ {len(rest)} more today" + (f" · {starred} starred from yesterday" if starred else "") if rest else ""
    blocks = [_sec(body)]
    if more:
        blocks.append(_sec(more))
    if calendar:
        blocks.append(_sec(f"Calendar: {calendar}"))
    blocks.append(_actions(_btn("Show all", "show_all"), _btn("Brain dump", "brain_dump"),
                           _btn("I'm overwhelmed", "overwhelmed")))
    return body, blocks


def checkin(items: list[Item], label: str, extra: str = "") -> tuple[str, list]:
    top, rest = t3.top3(items)
    done_n = 0  # filled by caller via extra when relevant
    if not top:
        text = f"{label}: you're clear for now."
        return text, [_sec(text)]
    lines = [f"{label}. Still open:"] + [f"• {line(i)}" for i in top]
    if extra:
        lines.append(extra)
    if rest:
        lines.append(f"+ {len(rest)} more folded in Show all")
    text = "\n".join(lines[:6])
    return text, [_sec(text), _actions(_btn("Show all", "show_all"), _btn("Brain dump", "brain_dump"),
                                       _btn("I'm overwhelmed", "overwhelmed"))]


def show_all(items: list[Item]) -> tuple[str, list]:
    r = t3.rank(items)
    if not r:
        return "Nothing open.", [_sec("Nothing open.")]
    blocks = [_sec("*Everything still open*")]
    for prop in ("P88", "HG", "Both"):
        group = [i for i in r if i.prop == prop]
        if not group:
            continue
        blocks.append(_sec(f"*{ {'P88':'Peak 88','HG':'Heritage Grove','Both':'Both'}[prop] }*"))
        for i in group[:20]:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": line(i)},
                           "accessory": _btn("Done", "item_done", i.id)})
    return "Everything still open", blocks[:50]


def confirmation(summary: str, token: str) -> tuple[str, list]:
    return summary, [_sec(summary), _actions(
        _btn("Approve", "confirm_approve", token, "primary"),
        _btn("Edit", "confirm_edit", token),
        _btn("Cancel", "confirm_cancel", token, "danger"), block_id=f"confirm_{token}")]


def filed(summary: str, undo_id: str) -> tuple[str, list]:
    return summary, [_sec(summary), _actions(_btn("Undo", "undo", undo_id))]


def question(text: str, options: list[str], token: str) -> tuple[str, list]:
    return text, [_sec(text), _actions(*[_btn(o, "answer", f"{token}|{o}") for o in options])]


def draft(text: str, token: str) -> list[tuple[str, list]]:
    """Drafts go out as TWO messages: the plain draft alone (long-press / hover copies only it),
    then the controls. Slack Block Kit has no copy-to-clipboard button."""
    return [(text, []), ("Draft above. Copy it from the message.", [
        _actions(_btn("Shorter", "draft_shorter", token), _btn("Warmer", "draft_warmer", token),
                 _btn("More formal", "draft_formal", token), _btn("Mark as sent", "draft_sent", token))])]


def overwhelm(due_now: Item | None, next_step: str, until_label: str, can_wait: int) -> tuple[str, list]:
    if due_now:
        text = (f"I've paused reminders until {until_label}.\nOnly one thing truly needs today: {line(due_now)}.\n"
                f"Next small step: {next_step}\nEverything else can wait until tomorrow.")
    else:
        text = f"I've paused reminders until {until_label}.\nNothing truly needs today. Everything can wait until tomorrow."
    btns = []
    if can_wait:
        btns.append(_btn("Move the rest to tomorrow", "move_rest_tomorrow"))
    btns += [_btn("Done: what's next?", "next_step"), _btn("Give me 15 min", "pause_15")]
    return text, [_sec(text), _actions(*btns)]


def shutdown(done: list[Item], moved: list[Item]) -> tuple[str, list]:
    text = (f"Done today: {len(done)} things (see #wins)\nMoved to tomorrow: {len(moved)} (already rescheduled)\n"
            "Nothing waiting on you to send.\n\nYou're clear. See you at 7.")
    return text, [_sec(text)]


def home_view(items: list[Item]) -> dict:
    top, rest = t3.top3(items)
    body = "\n".join(f"{n}. {line(i)}" for n, i in enumerate(top, 1)) or "Nothing due today."
    return {"type": "home", "blocks": [
        {"type": "header", "text": {"type": "plain_text", "text": "Ruby HQ"}},
        _sec(f"*Today's Top 3*\n{body}"),
        _sec("*Check-ins* 7:00 · 11:00 · 2:00 · 4:00 DAR · 5:00 shutdown"),
        _actions(_btn("Brain dump", "brain_dump"), _btn("I'm overwhelmed", "overwhelmed"),
                 _btn("Show my week", "show_week"))]}


# ---------------------------------------------------------------- DAR
def _money(n) -> str:
    return "—" if n is None else f"${n:,.0f}"


def _chunks(lines: list[str], limit: int = 2800) -> list[str]:
    out, cur = [], ""
    for ln in lines:
        if cur and len(cur) + len(ln) + 1 > limit:
            out.append(cur); cur = ""
        cur += ("\n" if cur else "") + ln[:limit]
    return out + ([cur] if cur else [])


def dar_preview(code: str, name: str, values: dict, needs: list[str], rows: list[dict]) -> tuple[str, list]:
    v = values
    note = f" _{v['rent_ready_note']}_" if v.get("rent_ready_note") else ""
    lines = [f"*DAR draft: {name}*",
             f"Occupancy {v.get('occupancy') or '—'} · Leased {v.get('leased') or '—'} · "
             f"On notice {v.get('on_notice') or '—'} · Evictions {v.get('evictions') or '—'} · "
             f"Availability {v.get('availability') or '—'}",
             f"Vacant {v.get('vacant') or '—'} · Rent ready {v.get('rent_ready') or '—'}{note} · "
             f"Yardi updated: {v.get('yardi') or '—'}",
             f"Top source: {v['top_source'] or '—'} · Prospects {v['new_prospects']} "
             f"(email {v['p_email']}, call {v['p_call']}, sms {v['p_sms']}, walk-in {v['p_walkin']}) · "
             f"Tours {v['tours']} · No-shows {v['no_shows']}",
             f"Leases today {v['new_leases_today']} · week {v['leases_week']} · Apps pending {v['pending_apps']}, "
             f"approved {v['approved_std']} standard / {v['approved_cond']} conditional, "
             f"cancelled today {v['cancelled_apps']}",
             f"Notices today {v['notices_today']} · week {v['notices_week']} · "
             f"Cancels/denials week {v['cancels_week']}"]
    for r in rows:
        lines.append(f"\n*{r['name'] or '(no name)'}* · {r['source'] or '—'} · {r['status'] or '—'} · "
                     f"move-in {r['move_in'] or '—'} · {r['floor_plan'] or '—'} · unit {r['unit_toured'] or '—'}")
        lines.append(f"_Tour details:_ {r['tour_details'] or '—'}")
        lines.append(f"_Objections:_ {r['objections'] or '—'}")
    lines.append(f"\n_Recommendations:_ {v.get('recommendations') or '—'}")
    if needs:
        lines.append("\n*Still needed:*\n" + "\n".join(f"• {n}" for n in needs))
    text = "\n".join(lines)
    return text, [_sec(c) for c in _chunks(lines)] + [_actions(
        _btn("Write to Google Doc", "dar_write", code, "primary"),
        _btn("Redraft", "dar_redraft", code), _btn("Not now", "dar_skip", code))]


def dar_numbers(code: str, name: str, m: dict, today_iso: str) -> str:
    if not m["has_roll"]:
        return f"*{name}*: no rent roll yet. Upload it and I'll track the numbers."
    stale = f" (rent roll from {m['roll_date']}; upload today's for exact numbers)" \
        if m["roll_date"] and m["roll_date"] < today_iso else ""
    goal = ""
    if m["goal"]:
        goal = f"\nGoal {m['goal']:g}%: " + (f"{m['goal_gap_units']} more move-in(s) to reach it"
                                              if m["goal_gap_units"] else "reached")
    return (f"*{name}*{stale}\n"
            f"Occupied {m['occupied']}/{m['total_units']} ({m['occupancy_pct']}%) · Leased {m['leased_pct']}% · "
            f"On notice {m['on_notice']} · Available {m['availability']} · Rent ready {m['rent_ready']}/{m['vacant']}"
            f"{goal}\n"
            f"Delinquent: {m['delinquent_units']} unit(s), {_money(m['delinquent_total'])}"
            + (f" ({m['delinquent_pct_of_rent']}% of rent)" if m["delinquent_pct_of_rent"] is not None else "")
            + f"\nVacancy loss: {_money(m['vacancy_loss'])}/mo"
            + (f" ({m['vacancy_loss_pct']}% of potential)" if m["vacancy_loss_pct"] is not None else "")
            + (f" · Loss to lease {_money(m['loss_to_lease'])}/mo" if m["loss_to_lease"] else ""))
