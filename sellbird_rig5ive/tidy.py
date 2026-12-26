"""Keep Sellbird's companies tidy: one record per business, every person linked
to a company, and locations written one way.

- **Duplicates.** The farm finds businesses on Google Maps that Sellbird's own
  discovery may already have under the same name in the same town, with no
  website to tell them apart. Such pairs are merged: the record with people or
  research on it is kept, it takes the other's service tag, notes and phone where
  it has none, and the other is deleted. A record that has people or research of
  its own is never deleted.
- **People with no company.** Imported people that carry a company name but no
  company record are linked to the company with their email's domain, or one is
  created (with that domain, so the treg and enrich steps can work on it). A
  shared mailbox domain (gmail.com and so on) is matched by company name instead.
- **Locations.** "Hobbs, New Mexico, USA" and "Hobbs, New Mexico" become "Hobbs, NM",
  the form the farm writes. Sellbird reads either for time zones; one form makes
  duplicates findable and counts honest.

- Tick step ``rig5ive.tidy``: every 6 hours, free (no paid calls).
  ``RIG5IVE_TIDY=false`` turns it off.
- ``sellbird rig5ive-tidy`` shows what it would change; ``--apply`` changes it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time

from sellbird_rig5ive.treg import load_state, save_state

logger = logging.getLogger("sellbird.rig5ive")

EVERY_SECONDS = 6 * 3600
SOURCE = "rig5ive_link"
FARM_SOURCE = "treg_maps"
STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI",
    "wyoming": "WY", "district of columbia": "DC",
}
CODES = set(STATES.values())
COUNTRY = {"usa", "us", "united states", "united states of america"}


def normal_location(loc: str) -> str:
    """'City, ST' for 'City, State[, USA]' or 'City, ST[, USA]'; anything else as is."""
    parts = [p.strip() for p in (loc or "").split(",") if p.strip()]
    if parts and parts[-1].lower() in COUNTRY:
        parts = parts[:-1]
    if len(parts) != 2 or re.search(r"\d", parts[0]):
        return loc or ""
    city, st = parts
    code = STATES.get(st.lower()) or (st.upper() if st.upper() in CODES else "")
    return f"{city}, {code}" if code else (loc or "")


def business_key(name: str, location: str) -> tuple[str, str] | None:
    from sellbird_rig5ive.enrich import norm_name, town_of
    city, st = town_of(normal_location(location))
    n = norm_name(name)
    return (n, f"{city.lower()}|{st}") if n and city else None


async def known_by_name(state, name: str, location: str) -> bool:
    """A company with this name in this town is already recorded."""
    key = business_key(name, location)
    if not key:
        return False
    first = key[0].split()[0]
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT name, COALESCE(location, '') FROM companies WHERE lower(name) LIKE ?",
            (f"%{first}%",)) as cur:
            rows = await cur.fetchall()
    return any(business_key(n, loc) == key for n, loc in rows)


# ── Locations ──

async def tidy_locations(state, apply: bool) -> list[str]:
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute("SELECT id, location FROM companies "
                              "WHERE COALESCE(location, '') <> ''") as cur:
            rows = await cur.fetchall()
        changes = [(normal_location(loc), cid) for cid, loc in rows if normal_location(loc) != loc]
        if apply and changes:
            await db.executemany("UPDATE companies SET location = ? WHERE id = ?", changes)
            await db.commit()
    return [f" locations: {len(changes)} rewritten as 'City, ST'"] if changes else []


# ── Duplicates ──

async def merge_duplicates(state, apply: bool) -> list[str]:
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT c.id, c.name, COALESCE(c.location, ''), COALESCE(c.domain, ''), "
            "COALESCE(c.source, ''), COALESCE(c.notes, ''), COALESCE(c.phone, ''), c.created_at, "
            "(SELECT COUNT(*) FROM prospects p WHERE p.company_id = c.id) + "
            "(SELECT COUNT(*) FROM observations o WHERE o.company_id = c.id) "
            "FROM companies c") as cur:
            rows = await cur.fetchall()
    groups: dict[tuple, list] = {}
    for r in rows:
        key = business_key(r[1], r[2])
        if key:
            groups.setdefault(key, []).append(r)
    merged, lines = 0, []
    for members in groups.values():
        if len(members) < 2 or not any(m[4] == FARM_SOURCE for m in members):
            continue
        # Two different websites are two businesses, whatever their names.
        if len({m[3].lower() for m in members if m[3]}) > 1:
            continue
        # Keep the one with people or research, then a website, then the oldest.
        members.sort(key=lambda m: (-m[8], m[3] == "", m[4] == FARM_SOURCE, m[7] or ""))
        keep, rest = members[0], members[1:]
        notes, phone = keep[5], keep[6]
        for m in rest:
            # Only the farm's copy is ever removed, and never one with
            # people or research of its own.
            if m[4] != FARM_SOURCE or m[8]:
                continue
            if "Lead with:" not in notes and "Lead with:" in m[5]:
                notes = f"{notes}\n{m[5]}".strip()
            phone = phone or m[6]
            merged += 1
            lines.append(f"   {keep[1]} ({keep[2]}): kept {keep[4] or 'record'}, "
                         f"merged {m[4]} duplicate")
            if apply:
                async with state._connect() as db:  # noqa: SLF001
                    await db.execute("DELETE FROM companies WHERE id = ? AND NOT EXISTS "
                                     "(SELECT 1 FROM prospects WHERE company_id = ?) AND NOT EXISTS "
                                     "(SELECT 1 FROM observations WHERE company_id = ?)",
                                     (m[0], m[0], m[0]))
                    await db.commit()
        if apply and (notes != keep[5] or phone != keep[6]):
            async with state._connect() as db:  # noqa: SLF001
                await db.execute("UPDATE companies SET notes = ?, phone = ? WHERE id = ?",
                                 (notes, phone, keep[0]))
                await db.commit()
    return ([f" duplicates: {merged} merged into the record already there", *lines[:8]]
            + ([f"   ... and {len(lines) - 8} more"] if len(lines) > 8 else [])) if merged else []


# ── People with no company ──

async def link_people(state, apply: bool) -> list[str]:
    from sellbird.models.company import Company
    from sellbird.state import FREE_MAIL_DOMAINS
    from sellbird_rig5ive.enrich import norm_name

    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT id, email, COALESCE(company, ''), COALESCE(industry, ''), "
            "COALESCE(company_size, '') FROM prospects "
            "WHERE COALESCE(company_id, '') = '' AND COALESCE(company, '') <> '' "
            "AND instr(email, '@') > 0 AND COALESCE(source, '') <> 'form'") as cur:
            people = await cur.fetchall()  # people who wrote in themselves are left as they are
        async with db.execute("SELECT id, name FROM companies") as cur:
            by_name: dict[str, list[str]] = {}
            for cid, name in await cur.fetchall():
                by_name.setdefault(norm_name(name), []).append(cid)
    linked = created = 0
    for pid, email, company, industry, size in people:
        domain = email.split("@", 1)[1].strip().lower()
        free = domain in FREE_MAIL_DOMAINS
        cid = None
        if not free:
            found = await state.get_company_by_domain(domain)
            cid = found.id if found else None
        if cid is None:
            same = by_name.get(norm_name(company), [])
            if len(same) == 1 and free:  # one company by that name, and no domain to go on
                cid = same[0]
        if cid is None:
            created += 1
            if apply:
                cid = await state.add_company(Company(
                    name=company, domain="" if free else domain,
                    website="" if free else f"https://{domain}",
                    industry=industry, company_size=size, source=SOURCE,
                    external_id=f"name:{norm_name(company)}" if free else ""))
        linked += 1
        if apply and cid:
            async with state._connect() as db:  # noqa: SLF001
                await db.execute("UPDATE prospects SET company_id = ? WHERE id = ? "
                                 "AND COALESCE(company_id, '') = ''", (cid, pid))
                await db.commit()
    return ([f" people: {linked} linked to a company ({created} companies created from "
             f"their email domain)"] if linked else [])


# ── Entry points ──

async def run(*, apply: bool) -> list[str]:
    from sellbird.state import StateManager

    state = StateManager()
    await state.init_db()
    lines = []
    lines += await tidy_locations(state, apply)
    lines += await merge_duplicates(state, apply)
    lines += await link_people(state, apply)
    if apply:
        s = load_state()
        s["tidy_last"] = time.time()
        save_state(s)
    return lines or [" nothing to tidy"]


async def tidy_tick(ctx) -> None:
    if os.environ.get("RIG5IVE_TIDY", "").lower() == "false":
        return
    if time.time() - load_state().get("tidy_last", 0) < EVERY_SECONDS:
        return
    try:
        for line in await run(apply=True):
            logger.info("rig5ive tidy:%s", line)
    except Exception as e:  # never stop the heartbeat
        logger.warning("rig5ive tidy step skipped: %s", e)


def _configure_cli(parser):
    parser.add_argument("--apply", action="store_true", help="make the changes (default: dry run)")

    def go(args):
        print(f"tidy{'' if args.apply else ' (dry run)'}:")
        for line in asyncio.run(run(apply=args.apply)):
            print(line)

    return go


def install(registry) -> None:
    registry.add_tick_step("rig5ive.tidy", tidy_tick)
    registry.add_cli_command("rig5ive-tidy", _configure_cli,
                             help="Merge duplicate companies, link people, tidy locations")
