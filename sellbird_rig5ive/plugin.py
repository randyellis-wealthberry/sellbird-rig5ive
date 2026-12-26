"""Sellbird ↔ rig5ive.com admin.

- ``rig5ive.known_lead``: a send rule that cancels cold email to anyone the
  admin already has as a lead (asked at send time, so it's never stale).
- ``sellbird rig5ive-boardy``: imports Boardy's intro emails into the admin.
- An optional tick step runs that import every 6 hours (RIG5IVE_BOARDY_IMPORT).
- ``gmail_pacing``: spaces out Gmail message reads so a restart doesn't hit the quota.
- ``enrich``: tags a service, fills locations and fixes El Paso time zones.
- ``quiet_logs``: drops the writer's harmless merge-field warning.
- ``calls``: emails a weekly call list of businesses with a phone but no email.
- ``draft_sendable``: drafts only for addresses the send gate allows.
- ``tidy``: merges farm duplicates, links people to companies, tidies locations.
- ``farm``: farms local-business leads from Google Maps through treg.to.
- ``treg``: verifies guessed emails and finds contacts through treg.to, capped monthly.
- ``feed``: imports the weekly GetLeads job leads Zapier emails over.
- ``lead_offer``: email 1 names each lead's own service (its ``Offer:`` line).
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path

import httpx

logger = logging.getLogger("sellbird.rig5ive")

BOARDY_SENDER = "boardy@boardy.ai"
STATE_FILE = "rig5ive_boardy.json"
AUTO_EVERY_SECONDS = 6 * 3600
# Boardy mail that never holds a lead: codes, calendar notices, newsletters.
SKIP_SUBJECT = re.compile(
    r"verification code|^invitation:|^canceled:|^updated invitation|boardy'?s list|"
    r"livestream|you're invited|demo day|pro access|tag me|iphone|going back|"
    r"calendar personality|negotiated with an ai|change your life|co-host|speedrun",
    re.IGNORECASE,
)


def _admin() -> str:
    return os.environ.get("RIG5IVE_ADMIN_URL", "https://rig5ive.com").rstrip("/")


def _token() -> str:
    return os.environ.get("LEAD_INGEST_TOKEN", "").strip()


# ── Send rule ────────────────────────────────────────────────────────────────

async def known_lead(check):
    """Cancel a cold email to someone the rig5ive admin already has as a lead.
    Hold (retry next cycle) when the admin can't answer, never send blind."""
    from sellbird.send_hooks import Cancel, Hold

    if not check.cold:
        return None  # replies and follow-ups to people who wrote back
    email = str(check.item.get("to_email") or "").strip()
    if not email:
        return None
    if not _token():
        return Hold("LEAD_INGEST_TOKEN isn't set, so the rig5ive admin can't be checked")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"{_admin()}/admin/leads/known",
                headers={"authorization": f"Bearer {_token()}"},
                json={"email": email},
            )
    except httpx.HTTPError as e:
        return Hold(f"couldn't reach the rig5ive admin ({type(e).__name__})")
    if r.status_code != 200:
        return Hold(f"the rig5ive admin answered {r.status_code}")
    body = r.json()
    if body.get("known"):
        return Cancel(
            f"already a rig5ive.com lead (#{body.get('id')}, {body.get('source')}, {body.get('status')})"
        )
    return None


# ── Boardy import ───────────────────────────────────────────────────────────

# Boardy writes to the personal Gmail. Composio needs the account named once
# more than one Gmail is connected (the rig5ive.com one is "rig5ive").
def _boardy_gmail() -> str:
    """The Composio Gmail account the Boardy import reads; set in Sellbird's .env."""
    return os.environ.get("RIG5IVE_BOARDY_GMAIL_ACCOUNT", "")


def _composio(slug: str, data: dict, account: str = "") -> dict:
    """Run a Composio tool through its CLI (signed in on this machine)."""
    out = subprocess.run(
        ["composio", "execute", slug, "-d", json.dumps(data)]
        + (["--account", account] if account else []),
        capture_output=True, text=True, timeout=120,
    )
    try:
        res = json.loads(out.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"composio {slug} failed: {(out.stderr or out.stdout)[:300]}")
    if res.get("storedInFile") and res.get("outputFilePath"):
        res = json.loads(Path(res["outputFilePath"]).read_text())
    if res.get("successful") is False:
        raise RuntimeError(f"composio {slug}: {res.get('error')}")
    return res.get("data", res)


def _state_path(config) -> Path:
    from sellbird.workspace_home import current_home  # Sellbird's data folder
    return Path(current_home().data_dir) / STATE_FILE


def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {"done": [], "last_run": 0}


EXTRACT_PROMPT = """You read emails from Boardy, an AI that introduces Randy Ellis (who runs \
Rig5ive Digital, a design and marketing agency) to people. Pull out the people \
Boardy is offering or introducing to Randy as possible clients or partners.

Return JSON: {{"people": [{{"name", "business", "linkedin", "email", "status", \
"call_at", "notes"}}]}}.
- Never return Randy himself.
- status: "new" when Boardy asks "Want the intro?" or offers someone; "contacted" \
when Boardy has made the introduction ("Boardy Intro: X + Randy", "you both said yes"); \
"booked" only when Boardy confirms a call is booked for a set time.
- call_at: ISO 8601 with offset for a booked call, else "".
- email: the person's address only if it appears in the email (intros often CC them), else "".
- linkedin: their https LinkedIn URL if given, else "".
- notes: one or two plain sentences, what the company does, its stage, and why \
Boardy suggested them, including any caveat Boardy gives (no budget confirmed, etc.).
- business: the company name as people write it (e.g. "YernCo", never a web domain like \
"yernco.com"); if none is named, a short description (e.g. "Santa Fe cat cafe").
- Return {{"people": []}} for anything that isn't an offer, an intro or a booking.

Subject: {subject}
Email (sent to {to}):
{body}
"""


async def _extract(brain, subject: str, to: str, body: str) -> list[dict]:
    from sellbird.untrusted import UNTRUSTED_RULE, fence

    prompt = UNTRUSTED_RULE + "\n\n" + EXTRACT_PROMPT.format(
        subject=subject[:200], to=to[:200], body=fence(body[:6000], "email from Boardy")
    )
    out = await brain.think_json(prompt, agent="rig5ive", task="boardy_extract")
    people = out.get("people") if isinstance(out, dict) else None
    return [p for p in people or [] if isinstance(p, dict)]


def _lead(person: dict, ref: str) -> dict | None:
    name = str(person.get("name") or "").strip()
    business = str(person.get("business") or "").strip()
    if len(name) < 2 or len(business) < 2 or name.lower().startswith("randy"):
        return None
    # A bare domain ("yernco.com") isn't a company name the admin can match.
    if re.fullmatch(r"(?:www\.)?[a-z0-9-]+(?:\.[a-z]{2,})+", business.lower()):
        business = re.sub(r"^www\.", "", business.lower()).split(".")[0]
    # Boardy calls get cancelled and moved, and statuses only move forward, so a
    # booked call is recorded as contacted with its time in the note.
    status = "contacted" if person.get("status") in ("contacted", "booked") else "new"
    notes = str(person.get("notes") or "").strip()
    if person.get("status") == "booked" and person.get("call_at"):
        notes = f"{notes} Call booked via Boardy for {person['call_at']}.".strip()
    lead = {"source": "boardy", "name": name[:200], "business": business[:200], "status": status, "ref": ref}
    email = str(person.get("email") or "").strip().lower()
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) and not email.endswith("boardy.ai"):
        lead["email"] = email
    link = str(person.get("linkedin") or "").strip()
    if link.startswith("https://"):
        lead["link"] = link[:300]
    if notes:
        lead["notes"] = notes[:4000]
    return lead


async def import_boardy(config, state, *, apply: bool, days: int = 30, limit: int = 50) -> list[str]:
    """Read recent Boardy emails and send the people in them to the admin.
    Returns a line per lead for the log or the terminal."""
    from sellbird.brain import Brain

    path = _state_path(config)
    seen = _load_state(path)
    done = set(seen.get("done", []))
    data = _composio("GMAIL_FETCH_EMAILS", account=_boardy_gmail(), data={
        "query": f"from:{BOARDY_SENDER} newer_than:{days}d",
        "max_results": limit, "include_payload": False, "verbose": False,
    })
    messages = [m for m in data.get("messages", []) if m.get("messageId")]
    brain = Brain(state, getattr(config, "brain", None))
    lines: list[str] = []
    for m in sorted(messages, key=lambda m: m.get("messageTimestamp") or ""):
        mid, subject = m["messageId"], str(m.get("subject") or "")
        if mid in done:
            continue
        if SKIP_SUBJECT.search(subject):
            done.add(mid)
            continue
        full = _composio("GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID", {"message_id": mid, "format": "full"},
                         account=_boardy_gmail())
        body = str(full.get("messageText") or "")
        people = await _extract(brain, subject, str(full.get("to") or ""), body)
        if brain.last_reply_empty:
            lines.append(f"  {mid}: the model didn't answer; will retry next run")
            continue
        leads = [lead for i, p in enumerate(people) if (lead := _lead(p, f"gmail:{mid}" + (f":{i + 1}" if len(people) > 1 else "")))]
        ok = True
        for lead in leads:
            label = f"{lead['business']} / {lead['name']} ({lead['status']})"
            if not apply:
                lines.append(f"  would send {label}  [{subject[:50]}]")
                continue
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    r = await client.post(
                        f"{_admin()}/admin/leads/ingest",
                        headers={"authorization": f"Bearer {_token()}"},
                        json=lead,
                    )
                res = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            except httpx.HTTPError as e:
                ok = False
                lines.append(f"  {label}: admin unreachable ({type(e).__name__}); will retry")
                continue
            if r.status_code >= 500:
                ok = False
            what = ("created" if res.get("created") else "updated" if res.get("updated") else "already there") if r.status_code == 200 else res.get("error", r.status_code)
            lines.append(f"  {label}: {what} #{res.get('id', '-')}")
        if apply and ok:
            done.add(mid)
    if apply:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"done": sorted(done), "last_run": int(time.time())}))
    return lines


async def boardy_tick(ctx):
    """Auto-import, at most every 6 hours, only when RIG5IVE_BOARDY_IMPORT=true."""
    if os.environ.get("RIG5IVE_BOARDY_IMPORT", "").lower() != "true" or not _token():
        return
    if time.time() - _load_state(_state_path(ctx.config)).get("last_run", 0) < AUTO_EVERY_SECONDS:
        return
    try:
        for line in await import_boardy(ctx.config, ctx.state, apply=True, days=14):
            logger.info("rig5ive boardy:%s", line)
    except Exception as e:  # an import problem must never stop the heartbeat
        logger.warning("rig5ive boardy import skipped: %s", e)


def _configure_cli(parser):
    parser.add_argument("--apply", action="store_true", help="send to the admin (default: dry run)")
    parser.add_argument("--days", type=int, default=30, help="how far back to read (default 30)")

    def run(args):
        import asyncio
        from sellbird.config import load_config, load_env
        from sellbird.state import StateManager

        load_env()  # Sellbird's .env, as `sellbird run` loads it
        config = load_config()
        if args.apply and not _token():
            raise SystemExit("LEAD_INGEST_TOKEN isn't set in .env")
        state = StateManager()

        async def go():
            await state.init_db()
            return await import_boardy(config, state, apply=args.apply, days=args.days)

        lines = asyncio.run(go())
        print(f"Boardy → rig5ive admin{'' if args.apply else ' (dry run)'}: {len(lines)} line(s)")
        for line in lines:
            print(line)

    return run


def install(registry):
    from sellbird_rig5ive import calls, draft_sendable, enrich, farm, feed, gmail_pacing, lead_offer, quiet_logs, tidy, treg
    lead_offer.install(registry)
    gmail_pacing.install(registry)
    feed.install(registry)
    treg.install(registry)
    farm.install(registry)
    enrich.install(registry)
    tidy.install(registry)
    calls.install(registry)
    draft_sendable.install(registry)
    quiet_logs.install(registry)
    registry.add_send_rule("rig5ive.known_lead", known_lead)
    registry.add_tick_step("rig5ive.boardy", boardy_tick)
    registry.add_cli_command("rig5ive-boardy", _configure_cli, help="Import Boardy intros into the rig5ive admin")
