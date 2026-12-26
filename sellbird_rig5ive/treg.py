"""Verify guessed emails and find contacts for company-only leads through treg.to.

Two jobs, both paid from the Rig5ive team's treg balance under one monthly cap:

- **Verify**: every prospect whose email is still a ``guess`` (never sent to) is
  checked with ``treg.people.email.verify``. The first 30 checks a day are free;
  after that they cost about a tenth of a cent.
- **Contacts**: every company with a domain and no person gets one decision maker:
  first from GetLeads' contact lookup (``getleadsio.people.decision_makers``,
  under a cent), then, if that has a name but no email, a verified email find
  (``treg.people.email.find``), and last Anymail Finder's decision-maker search
  (about $0.04, only charged when it finds someone). GetLeads and job-feed
  companies go first. A company is tried once every 90 days.

New people are added as ``verified`` with the company's "Lead with" service, so
the writer drafts for them. Drafts are only drafts: sending is the user's call.

- Tick step ``rig5ive.treg``: every 6 hours. ``RIG5IVE_TREG=false`` turns it off.
- ``sellbird rig5ive-treg`` dry-runs; ``--apply`` does it; ``--status`` shows spend.
- Cap: ``RIG5IVE_TREG_MONTHLY_USD`` (default 10), at most a twentieth of it a day.
- Token: ``TREG_TOKEN``, else the treg CLI's sign-in in ~/.treg/config.json.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

logger = logging.getLogger("sellbird.rig5ive")

BASE = "https://treg.to/call/"
STATE_FILE = "rig5ive_treg.json"
EVERY_SECONDS = 6 * 3600
RETRY_DAYS = 90
SOURCE = "treg"
VERIFY_PER_TICK = 40
CONTACTS_PER_TICK = 15
# treg's verdicts mapped to Sellbird's honesty statuses; anything else stays a guess.
VERDICTS = {"valid": "verified", "invalid": "invalid", "catch_all": "risky",
            "catch-all": "risky", "accept_all": "risky", "risky": "risky"}
SENIORITY_ORDER = ("owner", "founder", "c_suite", "c-level", "partner", "vp", "director",
                   "head", "manager")


class Budget(Exception):
    """The monthly or daily cap is reached, or treg refused for funds."""


def monthly_cap() -> float:
    try:
        return max(0.0, float(os.environ.get("RIG5IVE_TREG_MONTHLY_USD", "10")))
    except ValueError:
        return 10.0


def _token() -> str:
    tok = os.environ.get("TREG_TOKEN", "").strip()
    if tok:
        return tok
    try:
        return json.loads((Path.home() / ".treg" / "config.json").read_text()).get("token", "")
    except (OSError, json.JSONDecodeError):
        return ""


def _state_path() -> Path:
    from sellbird.workspace_home import current_home
    return Path(current_home().data_dir) / STATE_FILE


def load_state() -> dict:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(s: dict) -> None:
    _state_path().write_text(json.dumps(s, indent=1, sort_keys=True))


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class Treg:
    """A small treg client that keeps the spend ledger in the state file."""

    def __init__(self, state: dict, *, apply: bool):
        self.state = state
        self.apply = apply
        self.spent_now = 0.0
        self.token = _token()
        if not self.token:
            raise Budget("no treg token: set TREG_TOKEN or run `treg login`")
        state.setdefault("spend", {})

    def spent(self, key: str) -> float:
        return self.state["spend"].get(key, 0) / 1e6

    def room(self) -> float:
        cap = monthly_cap()
        month, day = _today()[:7], _today()
        return min(cap - self.spent(month), cap / 20 - self.spent(day))

    def _book(self, micro: int) -> None:
        for key in (_today()[:7], _today()):
            self.state["spend"][key] = self.state["spend"].get(key, 0) + micro
        self.spent_now += micro / 1e6

    async def call(self, endpoint: str, body: dict, *, max_usd: float) -> dict | None:
        """One call. Returns the JSON body, or None for a miss or a provider error."""
        if not self.apply:
            raise RuntimeError("dry run never calls treg")
        if endpoint.endswith(":free"):
            max_usd = 0.01
        elif self.room() < max_usd:
            raise Budget(f"treg cap reached (room ${max(self.room(), 0):.2f})")
        async with httpx.AsyncClient(timeout=120) as client:
            res = await client.post(BASE + endpoint, json=body, headers={
                "X-Treg-Token": self.token,
                "X-Treg-Route-Max-Cost": f"{max_usd:.4f}",
            })
        self._book(int(res.headers.get("x-treg-cost-micro") or 0))
        if res.status_code == 402 or "insufficient" in res.text[:300].lower():
            raise Budget("treg balance is empty: top up at https://treg.to")
        if res.status_code >= 400:
            logger.info("treg %s: HTTP %s %s", endpoint, res.status_code, res.text[:200])
            return None
        return res.json()


# ── Verify guesses ──

async def verify_guesses(state, client: Treg | None, limit: int) -> list[str]:
    s = client.state if client else load_state()
    tried = s.setdefault("verified_tried", {})
    cutoff = time.time() - 7 * 86400  # an inconclusive check is retried after a week
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT p.id, p.email FROM prospects p WHERE p.email_status = 'guess' "
            "AND p.email <> '' AND NOT (p.source = 'company_inbox' AND p.company_id <> '' "
            "AND EXISTS (SELECT 1 FROM prospects n WHERE n.company_id = p.company_id "
            "AND n.source <> 'company_inbox')) "
            "ORDER BY p.created_at DESC") as cur:
            rows = [r for r in await cur.fetchall() if tried.get(r[0], 0) < cutoff]
    if client is None:
        return [f" verify: {len(rows)} guessed addresses waiting (first 30 a day free)"]
    counts: dict[str, int] = {}
    for prospect_id, email in rows[:limit]:
        if s.get("free_day") != _today():
            s["free_day"], s["free_used"] = _today(), 0
        endpoint = "treg.people.email.verify"
        if s["free_used"] < 30:
            endpoint += ":free"
            s["free_used"] += 1
        data = await client.call(endpoint, {"email": email}, max_usd=0.01)
        if data is None and endpoint.endswith(":free"):  # daily free used up elsewhere
            s["free_used"] = 30
            data = await client.call("treg.people.email.verify", {"email": email}, max_usd=0.01)
        tried[prospect_id] = time.time()
        verdict = str(((data or {}).get("output") or {}).get("status") or "").lower()
        status = VERDICTS.get(verdict, "guess")
        counts[status] = counts.get(status, 0) + 1
        if status != "guess":
            await state.update_prospect_email(prospect_id, email, status)
    return [f" verify: {sum(counts.values())} checked: "
            + ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))] if counts else \
           [" verify: nothing to check"]


# ── Contacts for company-only leads ──

def _rank(c: dict) -> int:
    level = f"{c.get('seniority_level') or ''} {c.get('current_title') or ''}".lower()
    for i, word in enumerate(SENIORITY_ORDER):
        if word.replace("_", " ") in level or word in level:
            return i
    return len(SENIORITY_ORDER)


def own_site(domain: str) -> bool:
    """True for a business's own domain; False for a page on a host (x.castos.com,
    x.godaddysites.com) or a section of a big site (locations.dennys.com)."""
    labels = domain.split(".")
    if len(labels) == 2:
        return True
    return len(labels) == 3 and labels[1] in ("co", "com", "org", "net") and len(labels[2]) == 2


def _lead_with(notes: str) -> str:
    for line in (notes or "").split("\n"):
        if line.startswith("Lead with:"):
            return line.removeprefix("Lead with:").strip()
    return ""


async def find_person(client: Treg, domain: str) -> dict | None:
    """The best decision maker at a domain with a usable email, cheapest source first."""
    data = await client.call("getleadsio.people.decision_makers",
                             {"domain": domain, "limit": 3}, max_usd=0.005) or {}
    people = sorted(data.get("contacts") or [], key=_rank)
    for c in people:
        if c.get("work_email") and str(c.get("email_status", "")).upper() == "VALID":
            return {"first_name": c.get("first_name") or "", "last_name": c.get("last_name") or "",
                    "title": c.get("current_title") or "", "email": c["work_email"],
                    "linkedin_url": c.get("linkedin_url") or "", "via": "getleads"}
    for c in people[:1]:  # a name without an email: ask the verified email finder
        body = ({"linkedin_url": c["linkedin_url"]} if c.get("linkedin_url")
                else {"domain": domain, "full_name": c.get("full_name") or
                      f"{c.get('first_name', '')} {c.get('last_name', '')}".strip()})
        found = await client.call("treg.people.email.find", body, max_usd=0.05) or {}
        out = found.get("output") or {}
        if out.get("email") and out["email"].lower().endswith("@" + domain):
            return {"first_name": c.get("first_name") or out.get("first_name") or "",
                    "last_name": c.get("last_name") or out.get("last_name") or "",
                    "title": c.get("current_title") or "", "email": out["email"],
                    "linkedin_url": c.get("linkedin_url") or "", "via": "treg find"}
    found = await client.call("anymailfinder.people.decision_makers", {
        "domain": domain,
        "decision_maker_category": ["ceo", "operations", "marketing", "sales"],
    }, max_usd=0.05) or {}
    email = found.get("valid_email") or (found.get("email") if found.get("email_status") == "valid" else "")
    if email:
        return {"first_name": found.get("person_first_name") or "",
                "last_name": found.get("person_last_name") or "",
                "title": found.get("person_job_title") or "", "email": email,
                "linkedin_url": found.get("person_linkedin_url") or "", "via": "anymailfinder"}
    return None


ROLE_ADDRESSES = {"info", "office", "contact", "admin", "sales", "hello", "support",
                  "service", "team", "mail", "inquiries", "enquiries", "frontdesk", "help"}


async def _inbox_companies(state, company_ids: list[str]) -> set[str]:
    """Which of these companies already have a (general inbox) prospect."""
    if not company_ids:
        return set()
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            f"SELECT DISTINCT company_id FROM prospects WHERE company_id IN "
            f"({','.join('?' for _ in company_ids)})", company_ids) as cur:
            return {r[0] for r in await cur.fetchall()}


async def retire_inboxes(state, company_id: str, person: str) -> int:
    """Once a named person is found, stop the company's general inbox from
    being emailed too: reject its drafts that are still waiting for review
    (nothing sent or approved is touched, and its status stays as it is, so
    the writer doesn't draft it again), and note why. Returns drafts rejected.

    An inbox still 'new' has no draft to reject. Today every such inbox is a
    guess or invalid, which the writer skips, and verify_guesses no longer
    checks inbox guesses at a company with a named person, so none becomes
    writable here."""
    rejected = 0
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT id FROM prospects WHERE company_id = ? AND source = 'company_inbox' "
            "AND status IN ('new', 'queued')", (company_id,)) as cur:
            inboxes = [r[0] for r in await cur.fetchall()]
        items = []
        for pid in inboxes:
            async with db.execute(
                "SELECT id FROM outbox WHERE prospect_id = ? AND status = 'pending_review'",
                (pid,)) as cur:
                items += [r[0] for r in await cur.fetchall()]
    for item in items:
        rejected += await state.reject_outbox_item(item)
    if inboxes:
        note = (f"Named contact found ({datetime.now(timezone.utc):%Y-%m-%d}, treg): {person}. "
                f"This inbox's waiting drafts were rejected so the company gets one email.")
        async with state._connect() as db:  # noqa: SLF001
            for pid in inboxes:
                await db.execute(
                    "UPDATE prospects SET deal_notes = TRIM(COALESCE(deal_notes, '') || "
                    "char(10) || ?) WHERE id = ?", (note, pid))
            await db.commit()
    return rejected


async def find_contacts(state, client: Treg | None, limit: int) -> list[str]:
    from sellbird.models.prospect import Prospect

    s = client.state if client else load_state()
    tried = s.setdefault("contacts_tried", {})
    cutoff = time.time() - RETRY_DAYS * 86400
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT c.id, c.name, c.domain, COALESCE(c.notes, ''), COALESCE(c.industry, ''), "
            "COALESCE(c.company_size, '') FROM companies c "
            "WHERE COALESCE(c.domain, '') <> '' "
            # nobody there yet, or only general inboxes nobody has emailed
            "AND NOT EXISTS (SELECT 1 FROM prospects p WHERE p.company_id = c.id AND NOT ("
            "p.source = 'company_inbox' AND p.status IN ('new', 'queued') AND NOT EXISTS ("
            "SELECT 1 FROM outbox o WHERE o.prospect_id = p.id "
            "AND o.status NOT IN ('pending_review', 'rejected')))) "
            "ORDER BY EXISTS (SELECT 1 FROM prospects p WHERE p.company_id = c.id) DESC, "
            "(COALESCE(c.notes, '') LIKE 'GetLeads (%' OR c.notes LIKE 'treg farm (%') DESC, "
            "(c.notes LIKE '%priority A%') DESC, c.created_at DESC") as cur:
            rows = [r for r in await cur.fetchall() if tried.get(r[0], 0) < cutoff]
    if client is None:
        inbox = await _inbox_companies(state, [r[0] for r in rows])
        first = sum(1 for r in rows if r[3].startswith(("GetLeads (", "treg farm (")))
        return [f" contacts: {len(rows)} companies without a named person: "
                f"{len(inbox)} with only a general inbox (first), then {first} from GetLeads "
                f"or the farm"]
    lines, added = [], 0
    for company_id, name, domain, notes, industry, size in rows[:limit]:
        domain = domain.lower().removeprefix("www.")
        tried[company_id] = time.time()
        if not own_site(domain):  # a page on someone else's host: its people aren't this lead
            continue
        person = await find_person(client, domain)
        if not person or not person["first_name"]:
            continue
        email = person["email"].strip().lower()
        if email.split("@")[0] in ROLE_ADDRESSES:  # info@ under a name is no upgrade
            continue
        if await state.get_prospect_by_email(email) is not None or \
                await state.suppressed_among([email]):
            continue
        service = _lead_with(notes)
        pnotes = "\n".join(x for x in (
            f"Offer: {service}" if service else "",
            *[ln for ln in notes.split("\n") if ln.startswith(("Found:", "Opening line:"))],
        ) if x)
        prospect_id = await state.add_prospect(Prospect(
            company_id=company_id, first_name=person["first_name"],
            last_name=person["last_name"], email=email, email_status="verified",
            email_verified=True, linkedin_url=person["linkedin_url"],
            title=person["title"] or "Owner", source=SOURCE, source_url=f"https://{domain}",
            score=70 if notes.startswith(("GetLeads (", "treg farm (")) else 50, personalization_notes=pnotes,
            company=name, industry=industry, company_size=size), lead_source="import")
        if notes:
            async with state._connect() as db:  # noqa: SLF001
                await db.execute("UPDATE prospects SET next_step = ?, deal_notes = ? WHERE id = ?",
                                 (f"Lead with {service}" if service else "", notes, prospect_id))
                await db.commit()
        added += 1
        retired = await retire_inboxes(state, company_id, f"{person['first_name']} "
                                       f"{person['last_name']}".strip())
        lines.append(f"   + {name}: {person['first_name']} {person['last_name']}, "
                     f"{person['title'] or 'no title'} ({person['via']})"
                     + (f"; general-inbox draft(s) rejected: {retired}" if retired else ""))
    if added:
        await state.log_action("people_imported", "rig5ive_treg", {"added": added})
    return [f" contacts: {min(limit, len(rows))} companies tried, {added} people added", *lines]


# ── Entry points ──

async def run(*, apply: bool, verify: int = VERIFY_PER_TICK,
              contacts: int = CONTACTS_PER_TICK) -> list[str]:
    from sellbird.state import StateManager

    state = StateManager()
    await state.init_db()
    s = load_state()
    client = Treg(s, apply=True) if apply else None
    lines: list[str] = []
    try:
        if verify:
            lines += await verify_guesses(state, client, verify)
        if contacts:
            lines += await find_contacts(state, client, contacts)
    except Budget as e:
        lines.append(f" stopped: {e}")
    finally:
        if client:
            s["last_run"] = time.time()
            save_state(s)
            lines.append(f" spent ${client.spent_now:.4f} this run; "
                         f"${client.spent(_today()[:7]):.2f} of ${monthly_cap():.2f} this month")
    return lines


def status_lines() -> list[str]:
    s = load_state()
    spend = s.get("spend", {})
    month = _today()[:7]
    return [f" treg spend {month}: ${spend.get(month, 0) / 1e6:.2f} of ${monthly_cap():.2f}"
            f" (today ${spend.get(_today(), 0) / 1e6:.2f})",
            f" verified tried: {len(s.get('verified_tried', {}))}, "
            f"companies tried: {len(s.get('contacts_tried', {}))}"]


async def treg_tick(ctx) -> None:
    if os.environ.get("RIG5IVE_TREG", "").lower() == "false":
        return
    if time.time() - load_state().get("last_run", 0) < EVERY_SECONDS:
        return
    try:
        for line in await run(apply=True):
            logger.info("rig5ive treg:%s", line)
    except Exception as e:  # never stop the heartbeat
        logger.warning("rig5ive treg step skipped: %s", e)


def _configure_cli(parser):
    parser.add_argument("--apply", action="store_true", help="call treg (default: dry run)")
    parser.add_argument("--status", action="store_true", help="show spend and stop")
    parser.add_argument("--verify", type=int, default=VERIFY_PER_TICK, help="guesses to check")
    parser.add_argument("--contacts", type=int, default=CONTACTS_PER_TICK,
                        help="companies to find a person for")

    def go(args):
        from sellbird.config import load_env
        load_env()
        if args.status:
            lines = status_lines()
        else:
            print(f"treg{'' if args.apply else ' (dry run)'}:")
            lines = asyncio.run(run(apply=args.apply, verify=args.verify,
                                    contacts=args.contacts))
        for line in lines:
            print(line)

    return go


def install(registry) -> None:
    registry.add_tick_step("rig5ive.treg", treg_tick)
    registry.add_cli_command("rig5ive-treg", _configure_cli,
                             help="Verify guesses and find contacts through treg.to")
