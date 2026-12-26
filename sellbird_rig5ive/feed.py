"""Import the weekly GetLeads job-post leads that Zapier emails over.

The Zapier workflow "GetLeads Jobs to Sellbird" searches job posts, keeps small
local businesses with AI triage, and emails them as JSON to
the rig5ive.com hand-off inbox with "[sellbird-feed]" in the subject. This reads those
emails through Composio (Gmail account "rig5ive"), imports each lead with the
GetLeads importer (company only, since job posts name no contact), then labels
the email "sellbird-imported" and archives it.

- Tick step ``rig5ive.feed``: at most every 3 hours. Set
  RIG5IVE_FEED_IMPORT=false to turn it off.
- ``sellbird rig5ive-feed`` runs it by hand (dry run without --apply).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path

from sellbird_rig5ive.getleads_import import SCORES, SERVICES, run

logger = logging.getLogger("sellbird.rig5ive")

GMAIL_ACCOUNT = os.environ.get("RIG5IVE_FEED_GMAIL_ACCOUNT", "rig5ive")
DONE_LABEL = "sellbird-imported"
QUERY = f'subject:"[sellbird-feed]" -label:{DONE_LABEL} newer_than:30d'
EVERY_SECONDS = 3 * 3600
STATE_FILE = "rig5ive_feed.json"


def _composio(slug: str, data: dict) -> dict:
    from sellbird_rig5ive.plugin import _composio as call
    return call(slug, data, account=GMAIL_ACCOUNT)


def _state_path() -> Path:
    from sellbird.workspace_home import current_home
    return Path(current_home().data_dir) / STATE_FILE


def _load_state() -> dict:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, json.JSONDecodeError):
        return {"done": [], "last_run": 0}


def _save_state(s: dict) -> None:
    s["done"] = s.get("done", [])[-500:]
    _state_path().write_text(json.dumps(s, indent=1))


def parse_feed(text: str) -> list[dict]:
    """The leads in one hand-off email. Gmail wraps long plain-text lines, which
    puts line breaks inside JSON strings, so parse leniently and unwrap them."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON in the email")
    data = json.loads(text[start:end + 1], strict=False)
    leads = data.get("leads") or []
    clean = lambda v: re.sub(r"\s+", " ", str(v or "")).strip()  # noqa: E731
    return [{k: (clean(v) if not isinstance(v, list) else [clean(x) for x in v])
             for k, v in lead.items()} for lead in leads if isinstance(lead, dict)]


def to_person(lead: dict) -> dict:
    """A feed lead in the importer's row shape (company only)."""
    service = lead.get("service", "")
    if service not in SERVICES.values():
        service = SERVICES["visibility"]
    domain = lead.get("domain", "").lower().removeprefix("www.")
    titles = ", ".join(lead.get("titles") or [])
    checked = "; ".join(x for x in (
        f"Job post: {lead['posting_url']}" if lead.get("posting_url") else "",
        f"Roles: {titles}" if titles else "",
    ) if x)
    priority = (lead.get("priority") or "C")[:1].upper()
    return {
        "sheet": "jobs feed", "priority": priority, "score": SCORES.get(priority, 50),
        "company": lead.get("company", ""), "first_name": "", "last_name": "", "title": "",
        "email": "", "phone": "", "linkedin_url": "",
        "city": lead.get("city", ""), "state": lead.get("state", ""),
        "website": f"https://{domain}" if domain else "", "domain": domain,
        "industry": "", "company_size": "",
        "found": lead.get("found", ""), "opener": lead.get("opener", ""),
        "service": service, "sheet_service": service,
        "checked": checked, "site_note": "", "sheet_notes": "",
    }


def _label_id() -> str:
    data = _composio("GMAIL_CREATE_LABEL", {"label_name": DONE_LABEL})
    return str(data.get("id") or data.get("labelId") or data.get("response_data", {}).get("id") or "")


async def import_feed(*, apply: bool) -> list[str]:
    state = _load_state()
    done = set(state.get("done", []))
    data = _composio("GMAIL_FETCH_EMAILS", {"query": QUERY, "max_results": 10,
                                            "include_payload": True, "verbose": True})
    messages = [m for m in data.get("messages", []) if m.get("messageId") not in done]
    lines: list[str] = []
    label = ""
    for m in sorted(messages, key=lambda m: m.get("messageTimestamp") or ""):
        mid, subject = m["messageId"], m.get("subject", "")
        try:
            people = [to_person(x) for x in parse_feed(m.get("messageText") or "")]
        except (ValueError, json.JSONDecodeError) as e:
            lines.append(f" {subject}: could not read ({e}), left in the inbox")
            continue
        people = [p for p in people if p["company"]]
        report = await run(people, apply=apply, check_addresses=False)
        new = len(people) - len(report["company_reused"])
        lines.append(f" {subject}: {len(people)} leads, {new} new companies, "
                     f"{len(report['company_reused'])} already in Sellbird")
        if apply:
            done.add(mid)
            try:
                label = label or _label_id()
                _composio("GMAIL_ADD_LABEL_TO_EMAIL", {
                    "message_id": mid,
                    "add_label_ids": [label] if label else [],
                    "remove_label_ids": ["INBOX", "UNREAD"],
                })
            except Exception as e:  # imported already; the done list stops a repeat
                lines.append(f"   (could not label/archive the email: {e})")
    if apply:
        state["done"] = sorted(done)
        state["last_run"] = time.time()
        _save_state(state)
    return lines or [" no new [sellbird-feed] emails"]


async def feed_tick(ctx) -> None:
    if os.environ.get("RIG5IVE_FEED_IMPORT", "").lower() == "false":
        return
    if time.time() - _load_state().get("last_run", 0) < EVERY_SECONDS:
        return
    try:
        for line in await import_feed(apply=True):
            logger.info("rig5ive feed:%s", line)
    except Exception as e:  # never stop the heartbeat
        logger.warning("rig5ive feed import skipped: %s", e)


def _configure_cli(parser):
    parser.add_argument("--apply", action="store_true", help="Import (default: dry run)")

    def go(args):
        from sellbird.config import load_env
        load_env()
        print(f"GetLeads jobs feed{'' if args.apply else ' (dry run)'}:")
        for line in asyncio.run(import_feed(apply=args.apply)):
            print(line)

    return go


def install(registry) -> None:
    registry.add_tick_step("rig5ive.feed", feed_tick)
    registry.add_cli_command("rig5ive-feed", _configure_cli,
                             help="Import GetLeads job leads emailed by Zapier")
