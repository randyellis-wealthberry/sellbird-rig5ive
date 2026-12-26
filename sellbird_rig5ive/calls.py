"""A weekly call list of businesses Sellbird can't email.

Many local businesses the farm finds have a phone number and no website or
email, so Sellbird has no way to reach them. Each Monday morning (Sellbird's
time zone) this emails a list of up to 25 of them that haven't been on a list
yet: name, phone, town, the service to lead with and what was found, with the
Google Maps link. Priority A first, then B, then C, newest first.

The list goes from and to your own Gmail through Composio (account
RIG5IVE_FEED_GMAIL_ACCOUNT, default "rig5ive"), addressed to RIG5IVE_CALLS_TO.
Without RIG5IVE_CALLS_TO nothing is sent. Listed companies are remembered in
the add-on's state file so each list is new names.

- Tick step ``rig5ive.calls``. ``RIG5IVE_CALLS=false`` turns it off.
- ``sellbird rig5ive-calls`` prints the next list; ``--send`` emails it now.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time
from datetime import datetime

from sellbird_rig5ive.treg import load_state, save_state

logger = logging.getLogger("sellbird.rig5ive")

PER_LIST = 25
SEND_WEEKDAY = 0  # Monday
SEND_HOUR = 7


def _line(notes: str, prefix: str) -> str:
    for ln in (notes or "").split("\n"):
        if ln.startswith(prefix):
            return ln[len(prefix):].strip()
    return ""


async def next_list(state, listed: dict, limit: int = PER_LIST) -> list[dict]:
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT c.id, c.name, c.phone, COALESCE(c.location, ''), COALESCE(c.industry, ''), "
            "COALESCE(c.notes, ''), COALESCE(c.source_url, '') FROM companies c "
            "WHERE COALESCE(c.domain, '') = '' AND COALESCE(c.phone, '') <> '' "
            "AND NOT EXISTS (SELECT 1 FROM prospects p WHERE p.company_id = c.id) "
            "ORDER BY CASE WHEN c.notes LIKE '%priority A%' THEN 0 "
            "WHEN c.notes LIKE '%priority B%' THEN 1 ELSE 2 END, c.created_at DESC") as cur:
            rows = await cur.fetchall()
    out = []
    for cid, name, phone, loc, industry, notes, url in rows:
        if cid in listed:
            continue
        m = re.search(r"priority ([ABC])", notes)
        out.append({"id": cid, "name": name, "phone": phone, "town": loc, "industry": industry,
                    "priority": m.group(1) if m else "", "service": _line(notes, "Lead with:"),
                    "found": _line(notes, "Found:"),
                    "maps": url if "google.com/maps" in url else _line(notes, "Checked:")})
        if len(out) >= limit:
            break
    return out


def as_text(rows: list[dict]) -> str:
    return "\n".join(
        f"{i}. [{r['priority'] or '-'}] {r['name']}, {r['town']}: {r['phone']}\n"
        f"   {r['service'] or 'no service tagged'}. {r['found']}"
        for i, r in enumerate(rows, 1))


def as_html(rows: list[dict], remaining: int) -> str:
    e = html.escape
    trs = "".join(
        f"<tr><td>{e(r['priority'] or '-')}</td><td><b>{e(r['name'])}</b><br>"
        f"<small>{e(r['industry'])}</small></td><td>{e(r['town'])}</td>"
        f"<td><a href=\"tel:{e(re.sub(r'[^0-9+]', '', r['phone']))}\">{e(r['phone'])}</a></td>"
        f"<td>{e(r['service'])}<br><small>{e(r['found'])}</small></td>"
        f"<td>{'<a href=' + chr(34) + e(r['maps']) + chr(34) + '>Maps</a>' if r['maps'] else ''}</td></tr>"
        for r in rows)
    return (
        "<p>Businesses Sellbird found with a phone number but no website or email. "
        "Listen first, as in the emails: ask what's taking up their week, and offer the "
        "tagged checkup only if they name a need.</p>"
        "<table cellpadding=\"6\" style=\"border-collapse:collapse\" border=\"1\">"
        "<tr><th>Pri</th><th>Business</th><th>Town</th><th>Phone</th><th>Lead with</th><th></th></tr>"
        f"{trs}</table><p><small>{remaining} more on later lists. Sent by the Rig5ive "
        "add-on for Sellbird.</small></p>")


async def run(*, send: bool, limit: int = PER_LIST) -> list[str]:
    from sellbird.state import StateManager
    from sellbird_rig5ive.feed import _composio

    state = StateManager()
    await state.init_db()
    s = load_state()
    listed = s.setdefault("calls_listed", {})
    rows = await next_list(state, listed, limit=10_000)
    remaining = max(0, len(rows) - limit)
    rows = rows[:limit]
    if not rows:
        return [" calls: no phone-only businesses left to list"]
    if not send:
        return [f" calls: next list has {len(rows)} ({remaining} more after it)", as_text(rows)]
    to = os.environ.get("RIG5IVE_CALLS_TO", "").strip()
    if not to:
        return [" calls: RIG5IVE_CALLS_TO is not set, so the list was not sent"]
    _composio("GMAIL_SEND_EMAIL", {
        "recipient_email": to, "is_html": True,
        "subject": f"[rig5ive-calls] {len(rows)} businesses to call this week",
        "body": as_html(rows, remaining)})
    now = time.time()
    for r in rows:
        listed[r["id"]] = now
    s["calls_last"] = now
    save_state(s)
    return [f" calls: emailed a list of {len(rows)} ({remaining} more on later lists)"]


def _due(last: float) -> bool:
    now = datetime.now()
    if now.weekday() != SEND_WEEKDAY or now.hour < SEND_HOUR:
        return False
    return time.time() - last > 3 * 86400  # once per Monday


async def calls_tick(ctx) -> None:
    if os.environ.get("RIG5IVE_CALLS", "").lower() == "false":
        return
    if not _due(load_state().get("calls_last", 0)):
        return
    try:
        for line in await run(send=True):
            logger.info("rig5ive calls:%s", line.split("\n")[0])
    except Exception as e:  # never stop the heartbeat
        logger.warning("rig5ive calls step skipped: %s", e)


def _configure_cli(parser):
    parser.add_argument("--send", action="store_true", help="email the list now")
    parser.add_argument("--limit", type=int, default=PER_LIST)

    def go(args):
        from sellbird.config import load_env
        load_env()
        for line in asyncio.run(run(send=args.send, limit=args.limit)):
            print(line)

    return go


def install(registry) -> None:
    registry.add_tick_step("rig5ive.calls", calls_tick)
    registry.add_cli_command("rig5ive-calls", _configure_cli,
                             help="Weekly call list of phone-only businesses")
