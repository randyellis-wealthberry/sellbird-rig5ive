"""Fill in what Sellbird's own leads lack: a service to lead with, a location
and the right time zone.

**Service.** People Sellbird discovered itself (not the tagged imports) have no
"Offer:" line, so the writer falls back to the stock audit offer. For each such
company with someone emailable and not yet contacted, this looks the business
up on Google Maps through treg (``treg.google.serp.maps``, the same free daily
searches the farm uses) and applies the farm's rules: a recent complaint about
calls or replies under 4.0 stars → Speed-to-Lead; a listing with no website or
under 10 reviews → Beacon; otherwise Online Visibility Check.

A listing counts only when it is clearly the same business: its website is the
company's domain, or its name matches and it is in the company's town. Anything
less leaves the lead untagged (tried again in 30 days), so a wrong business never
decides the offer. Drafts already written keep their text; the report says how
many of the re-tagged people have one.

**Location.** A company with no location gets the matched listing's town.

**Time zone.** Sellbird reads the zone from the company's state when it sends,
which puts El Paso County and Hudspeth County, Texas, in Central time; they run
on Mountain time. People there get ``America/Denver`` stored, which Sellbird
then uses as is.

- Tick step ``rig5ive.enrich``: every 6 hours. ``RIG5IVE_ENRICH=false`` turns it off.
- ``sellbird rig5ive-enrich`` dry-runs (looks up, writes nothing); ``--apply`` writes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timezone

from sellbird_rig5ive.farm import _call, site_domain, slow_reply_review
from sellbird_rig5ive.getleads_import import _swap_line
from sellbird_rig5ive.treg import Budget, Treg, load_state, save_state

logger = logging.getLogger("sellbird.rig5ive")

EVERY_SECONDS = 6 * 3600
COMPANIES_PER_RUN = 25
RETRY_DAYS = 30
TAG = "Maps (treg)"
BEACON = "Rig5ive Beacon: get found in local search"
SPEED = "Speed-to-Lead Test"
VISIBILITY = "Online Visibility Check"
# Texas places on Mountain time: El Paso County and Hudspeth County.
MOUNTAIN_TX = ("el paso", "socorro", "horizon city", "anthony", "canutillo", "clint",
               "fabens", "san elizario", "vinton", "tornillo", "fort bliss",
               "sierra blanca", "fort hancock", "dell city")
STOP_WORDS = {"inc", "llc", "co", "company", "corp", "corporation", "ltd", "the", "pllc",
              "pc", "lp", "llp", "and"}
STATES = {"new mexico": "NM", "texas": "TX", "arizona": "AZ", "oklahoma": "OK",
          "colorado": "CO", "utah": "UT", "california": "CA", "nevada": "NV"}


def norm_name(name: str) -> str:
    words = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower().replace("&", " and ")).split()
    return " ".join(w for w in words if w not in STOP_WORDS)


def town_of(location: str) -> tuple[str, str]:
    """(city, two-letter state) from "Hobbs, NM" or "Carlsbad, New Mexico, USA"."""
    parts = [p.strip() for p in (location or "").split(",") if p.strip()]
    if not parts:
        return "", ""
    city = parts[0]
    state = ""
    for p in parts[1:]:
        code = p.split()[0].upper() if p.split() else ""
        if len(code) == 2 and code.isalpha() and code != "US":
            state = code
            break
        if p.lower() in STATES:
            state = STATES[p.lower()]
            break
    return city, state


def same_business(company: dict, place: dict) -> str:
    """Why this listing is the company ("domain" / "name and town"), or ''."""
    dom = site_domain(place.get("website") or "")
    if dom and company["domain"] and dom == company["domain"]:
        return "domain"
    a, b = norm_name(company["name"]), norm_name(place.get("name") or "")
    if not a or not b:
        return ""
    short, long_ = sorted((a, b), key=len)
    named = a == b or (len(short.split()) >= 2 and long_.startswith(short))
    city, _ = town_of(company["location"])
    in_town = bool(city) and city.lower() in (place.get("address") or "").lower()
    # A listing with its own different website is a different business.
    if named and in_town and not (dom and company["domain"] and dom != company["domain"]):
        return "name and town"
    return ""


def place_town(address: str) -> str:
    m = re.search(r",\s*([^,]+),\s*([A-Z]{2})\s+\d{5}", address or "")
    return f"{m.group(1).strip()}, {m.group(2)}" if m else ""


async def service_for(client: Treg, place: dict) -> tuple[str, str]:
    """(service, the fact behind it) from a matched listing."""
    reviews = int(place.get("review_count") or 0)
    try:
        rating = float(place.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0.0
    if 0 < rating < 4.0 and place.get("place_id"):
        quote = await slow_reply_review(client, place["place_id"])
        if quote:
            return SPEED, f"Customers mention slow replies: {quote}"
    if not site_domain(place.get("website") or ""):
        return BEACON, "Its Google Maps listing doesn't link to a website of its own."
    if reviews < 10:
        return BEACON, f"Only {reviews} Google review(s) on its Maps listing."
    return VISIBILITY, f"{rating:.1f} stars from {reviews} Google reviews."


async def _companies_to_tag(state, tried: dict) -> list[dict]:
    cutoff = time.time() - RETRY_DAYS * 86400
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT DISTINCT c.id, c.name, COALESCE(c.domain, ''), COALESCE(c.location, ''), "
            "COALESCE(c.notes, ''), COALESCE(c.phone, '') FROM prospects p "
            "JOIN companies c ON c.id = p.company_id "
            "WHERE p.email_status IN ('verified', 'risky') AND p.status IN ('new', 'queued') "
            "AND COALESCE(p.next_step, '') NOT LIKE 'Lead with%' "
            "ORDER BY c.created_at DESC") as cur:
            rows = await cur.fetchall()
    return [{"id": r[0], "name": r[1], "domain": r[2].lower().removeprefix("www."),
             "location": r[3], "notes": r[4], "phone": r[5]}
            for r in rows if tried.get(r[0], 0) < cutoff]


async def tag_services(state, client: Treg | None, limit: int) -> list[str]:
    s = client.state if client else load_state()
    tried = s.setdefault("enrich_tried", {})
    companies = await _companies_to_tag(state, tried)
    if client is None:
        return [f" services: {len(companies)} companies have emailable people with no service"]
    tagged = people = drafted = located = 0
    unmatched: list[str] = []
    counts: dict[str, int] = {}
    for co in companies[:limit]:
        city, st = town_of(co["location"])
        query = " ".join(x for x in (co["name"], f"{city}, {st}" if city and st else city) if x)
        data = await _call(client, "treg.google.serp.maps", {"q": query}, 0.01) or {}
        tried[co["id"]] = time.time()
        places = (data.get("output") or {}).get("places") or []
        match = next(((p, why) for p in places if (why := same_business(co, p))), None)
        if not match:
            unmatched.append(co["name"])
            continue
        place, why = match
        service, found = await service_for(client, place)
        counts[service] = counts.get(service, 0) + 1
        maps = (f"https://www.google.com/maps/place/?q=place_id:{place['place_id']}"
                if place.get("place_id") else "")
        notes = _swap_line(co["notes"], "Lead with:", f"Lead with: {service}")
        if not any(ln.startswith("Found:") for ln in notes.split("\n")):
            notes = _swap_line(notes, "Found:", f"Found: {found}")
        if maps and maps not in notes:
            notes = f"{notes}\nChecked: {maps} ({TAG}, matched by {why})".strip()
        new_loc = co["location"] or place_town(place.get("address") or "")
        located += int(new_loc != co["location"])
        async with state._connect() as db:  # noqa: SLF001
            await db.execute(
                "UPDATE companies SET notes = ?, location = ?, "
                "phone = CASE WHEN COALESCE(phone, '') = '' THEN ? ELSE phone END WHERE id = ?",
                (notes, new_loc, place.get("phone") or "", co["id"]))
            async with db.execute(
                "SELECT id, COALESCE(personalization_notes, ''), COALESCE(next_step, '') "
                "FROM prospects WHERE company_id = ? AND status IN ('new', 'queued') "
                "AND COALESCE(next_step, '') NOT LIKE 'Lead with%'", (co["id"],)) as cur:
                rows = await cur.fetchall()
            for pid, pnotes, _ in rows:
                pnotes = _swap_line(pnotes, "Offer:", f"Offer: {service}", first=True)
                if not any(ln.startswith("Found:") for ln in pnotes.split("\n")):
                    pnotes = f"{pnotes}\nFound: {found}"
                await db.execute(
                    "UPDATE prospects SET personalization_notes = ?, next_step = ? WHERE id = ?",
                    (pnotes, f"Lead with {service}", pid))
                async with db.execute(
                    "SELECT 1 FROM outbox WHERE prospect_id = ? AND status = 'pending_review' "
                    "LIMIT 1", (pid,)) as cur2:
                    drafted += int(await cur2.fetchone() is not None)
                people += 1
            await db.commit()
        tagged += 1
    lines = [f" services: {min(limit, len(companies))} companies looked up, {tagged} matched "
             f"({people} people tagged: "
             + (", ".join(f"{v} {k.split(':')[0]}" for k, v in sorted(counts.items())) or "none")
             + f"), {len(unmatched)} not found on Maps"]
    if located:
        lines.append(f"   filled in {located} missing location(s)")
    if drafted:
        lines.append(f"   {drafted} of these people already have a draft written with the "
                     f"general offer; it keeps its text until redrafted")
    return lines


async def fix_time_zones(state, apply: bool) -> list[str]:
    """Store Mountain time for people at companies in El Paso or Hudspeth County, TX."""
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT p.id, COALESCE(c.location, '') FROM prospects p "
            "JOIN companies c ON c.id = p.company_id "
            "WHERE COALESCE(p.timezone, '') NOT IN ('America/Denver') "
            "AND p.status NOT IN ('closed', 'lost')") as cur:
            rows = await cur.fetchall()
    fix = []
    for pid, loc in rows:
        city, st = town_of(loc)
        if st == "TX" and city.lower() in MOUNTAIN_TX:
            fix.append(pid)
    if apply:
        for pid in fix:
            await state.set_prospect_timezone(pid, "America/Denver")
    return [f" time zones: {len(fix)} people in El Paso/Hudspeth County → Mountain time"
            if fix else " time zones: nothing to fix"]


async def run(*, apply: bool, companies: int = COMPANIES_PER_RUN) -> list[str]:
    from sellbird.state import StateManager

    state = StateManager()
    await state.init_db()
    s = load_state()
    client = Treg(s, apply=True) if apply else None
    lines: list[str] = []
    try:
        lines += await fix_time_zones(state, apply)
        lines += await tag_services(state, client, companies)
    except Budget as e:
        lines.append(f" stopped: {e}")
    finally:
        if client:
            s["enrich_last"] = time.time()
            save_state(s)
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            lines.append(f" spent ${client.spent_now:.4f}; ${client.spent(month):.2f} of the cap")
    return lines


async def enrich_tick(ctx) -> None:
    if os.environ.get("RIG5IVE_ENRICH", "").lower() == "false":
        return
    if time.time() - load_state().get("enrich_last", 0) < EVERY_SECONDS:
        return
    try:
        for line in await run(apply=True):
            logger.info("rig5ive enrich:%s", line)
    except Exception as e:  # never stop the heartbeat
        logger.warning("rig5ive enrich step skipped: %s", e)


def _configure_cli(parser):
    parser.add_argument("--apply", action="store_true", help="look up and write (default: dry run)")
    parser.add_argument("--companies", type=int, default=COMPANIES_PER_RUN)

    def go(args):
        from sellbird.config import load_env
        load_env()
        print(f"enrich{'' if args.apply else ' (dry run)'}:")
        for line in asyncio.run(run(apply=args.apply, companies=args.companies)):
            print(line)

    return go


def install(registry) -> None:
    registry.add_tick_step("rig5ive.enrich", enrich_tick)
    registry.add_cli_command("rig5ive-enrich", _configure_cli,
                             help="Tag a service, fill locations and fix time zones")
