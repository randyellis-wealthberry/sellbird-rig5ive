"""Farm local-business leads from Google Maps through treg.to.

Each run takes the next few (business type, town) pairs from a rotation across
Rig5ive's area, searches Google Maps for them (``treg.google.serp.maps``: 20
places a search, 30 searches a day free, then about $0.0003), and keeps the
independent businesses Sellbird doesn't have yet, with a reason to talk:

- **No real website** (none, or only a Facebook or builder page): Beacon, priority A.
- **Few reviews** (under 10): Beacon, priority B.
- **Rated under 4.0**: its recent reviews are read (``treg.google.maps.reviews``,
  30 a day free). A complaint about calls, replies or follow-up in the last year
  makes it Speed-to-Lead, priority A, quoting the review.
- Otherwise: Online Visibility Check, priority C.

Leads are added as companies (``source = treg_maps``). The treg contacts step
(``treg.py``) then finds a decision maker for those with a website, farm leads
first. Spend goes through the same ledger and monthly cap as ``treg.py``.

- Tick step ``rig5ive.farm``: every 6 hours. ``RIG5IVE_FARM=false`` turns it off.
- ``sellbird rig5ive-farm`` dry-runs (searches, adds nothing); ``--apply`` adds.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from sellbird_rig5ive.treg import Budget, Treg, load_state, own_site, save_state

logger = logging.getLogger("sellbird.rig5ive")

SOURCE = "treg_maps"
NOTES_TAG = "treg farm (Maps)"
EVERY_SECONDS = 6 * 3600
SEARCHES_PER_RUN = 20
FREE_PER_DAY = 30

TOWNS = [
    "Hobbs, NM", "Lovington, NM", "Carlsbad, NM", "Artesia, NM", "Roswell, NM",
    "Las Cruces, NM", "Albuquerque, NM", "Midland, TX", "Odessa, TX", "Lubbock, TX",
    "El Paso, TX", "Amarillo, TX",
]
TYPES = [
    "roofing contractor", "HVAC contractor", "plumber", "electrician", "dentist",
    "chiropractor", "law firm", "auto repair shop", "oilfield services company",
    "landscaping company", "med spa", "insurance agency", "accounting firm",
    "home builder", "pest control", "veterinarian",
]
CHAINS = re.compile(
    r"\b(state farm|allstate|farmers insurance|edward jones|h&r block|jackson hewitt|"
    r"aspen dental|western dental|heartland dental|jiffy lube|midas|meineke|firestone|"
    r"goodyear|pep boys|valvoline|take 5|christian brothers|terminix|orkin|"
    r"aaron's|servpro|mr\. rooter|roto-rooter|one hour|ars|banfield|vca|"
    r"walmart|walgreens|cvs|u-haul|autozone|o'reilly)\b", re.I)
NO_SITE_HOSTS = ("facebook.com", "instagram.com", "linktr.ee", "yelp.com", "google.com",
                 "business.site", "wixsite.com", "godaddysites.com", "square.site")
SLOW_REPLY = re.compile(
    r"(call(ed)? back|never (heard|got|returned|answered)|no (call|answer|response|reply)|"
    r"didn'?t (call|answer|respond|reply|show)|unresponsive|communicat|follow[- ]?(up|through)|"
    r"voicemail|ghost|hard to (reach|get a hold)|no one (answers|picked))", re.I)


def _free(client: Treg, endpoint: str) -> str:
    """``endpoint:free`` while today's free calls last, else the paid endpoint."""
    s = client.state.setdefault("free", {}).setdefault(endpoint, {})
    if s.get("day") != datetime.now(timezone.utc).strftime("%Y-%m-%d"):
        s.update(day=datetime.now(timezone.utc).strftime("%Y-%m-%d"), used=0)
    if s["used"] < FREE_PER_DAY:
        s["used"] += 1
        return endpoint + ":free"
    return endpoint


async def _call(client: Treg, endpoint: str, body: dict, max_usd: float) -> dict | None:
    name = _free(client, endpoint)
    data = await client.call(name, body, max_usd=max_usd)
    if data is None and name.endswith(":free"):  # free calls used up elsewhere today
        client.state["free"][endpoint]["used"] = FREE_PER_DAY
        data = await client.call(endpoint, body, max_usd=max_usd)
    return data


def site_domain(url: str) -> str:
    """The business's own domain from its Maps website, or '' when it has none."""
    if not url:
        return ""
    host = urlparse(url if "//" in url else "https://" + url).netloc.lower().split(":")[0]
    host = host.removeprefix("www.")
    if not host or any(host == h or host.endswith("." + h) for h in NO_SITE_HOSTS):
        return ""
    return host if own_site(host) else ""


def _city_state(address: str) -> tuple[str, str]:
    m = re.search(r",\s*([^,]+),\s*([A-Z]{2})\s+\d{5}", address or "")
    return (m.group(1).strip(), m.group(2)) if m else ("", "")


async def slow_reply_review(client: Treg, place_id: str) -> str:
    """A review from the last year that complains about calls or replies, or ''."""
    data = await _call(client, "treg.google.maps.reviews", {"place_id": place_id}, 0.01) or {}
    cutoff = datetime.now(timezone.utc) - timedelta(days=365)
    for r in (data.get("output") or {}).get("reviews") or []:
        try:
            when = datetime.fromisoformat(str(r.get("date", "")).replace("Z", "+00:00"))
        except ValueError:
            continue
        text = " ".join(str(r.get("text") or "").split())
        if when >= cutoff and str(r.get("rating")) in ("1", "2", "3") and SLOW_REPLY.search(text):
            return f"{r.get('rating')}-star review ({when:%b %Y}): \"{text[:180]}\""
    return ""


async def qualify(client: Treg, place: dict, kind: str) -> dict | None:
    name = (place.get("name") or "").strip()
    if not name or CHAINS.search(name):
        return None
    domain = site_domain(place.get("website") or "")
    reviews = int(place.get("review_count") or 0)
    try:
        rating = float(place.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0.0
    city, state = _city_state(place.get("address") or "")
    where = city or "town"
    if not domain:
        service, priority = "Rig5ive Beacon: get found in local search", "A"
        found = f"{kind.capitalize()} in {where} with no website of its own on Google Maps."
    elif reviews < 10:
        service, priority = "Rig5ive Beacon: get found in local search", "B"
        found = f"{kind.capitalize()} in {where} with only {reviews} Google review(s)."
    else:
        service, priority, found = "Online Visibility Check", "C", \
            f"{kind.capitalize()} in {where}, {rating:.1f} stars from {reviews} Google reviews."
        if 0 < rating < 4.0 and place.get("place_id"):
            quote = await slow_reply_review(client, place["place_id"])
            if quote:
                service, priority, found = "Speed-to-Lead Test", "A", \
                    f"Customers mention slow replies: {quote}"
    return {"name": name, "domain": domain, "website": f"https://{domain}" if domain else "",
            "phone": place.get("phone") or "", "city": city, "state": state,
            "industry": place.get("category") or kind, "cid": str(place.get("cid") or ""),
            "place_id": place.get("place_id") or "", "service": service,
            "priority": priority, "found": found,
            "maps": f"https://www.google.com/maps/place/?q=place_id:{place.get('place_id')}"
            if place.get("place_id") else ""}


def _pairs(start: int, n: int) -> list[tuple[str, str]]:
    allp = [(t, town) for town in TOWNS for t in TYPES]
    return [allp[(start + i) % len(allp)] for i in range(n)]


async def farm(*, apply: bool, searches: int = SEARCHES_PER_RUN) -> list[str]:
    from sellbird.models.company import Company
    from sellbird.state import StateManager
    from sellbird_rig5ive.enrich import place_town
    from sellbird_rig5ive.tidy import known_by_name

    state = StateManager()
    await state.init_db()
    s = load_state()
    start = s.get("farm_next", 0)
    pairs = _pairs(start, searches)
    if not apply:
        return [f" farm (dry run): next {len(pairs)} searches, e.g. "
                + "; ".join(f"{k} in {t}" for k, t in pairs[:4]),
                f" rotation {start} of {len(TOWNS) * len(TYPES)}"]
    client = Treg(s, apply=True)
    counts = {"A": 0, "B": 0, "C": 0}
    seen = skipped = 0
    lines: list[str] = []
    try:
        for i, (kind, town) in enumerate(pairs):
            data = await _call(client, "treg.google.serp.maps", {"q": f"{kind} in {town}"}, 0.01)
            s["farm_next"] = (start + i + 1) % (len(TOWNS) * len(TYPES))
            for place in ((data or {}).get("output") or {}).get("places") or []:
                seen += 1
                ext = f"maps:{place.get('cid') or place.get('place_id')}"
                dom = site_domain(place.get("website") or "")
                if (dom and await state.get_company_by_domain(dom)) or \
                        await state.get_company_by_external_id(ext) or \
                        await known_by_name(state, place.get("name") or "",
                                            place_town(place.get("address") or "")):
                    skipped += 1
                    continue
                lead = await qualify(client, place, kind)
                if not lead:
                    skipped += 1
                    continue
                notes = "\n".join(x for x in (
                    f"{NOTES_TAG}, priority {lead['priority']}",
                    f"Lead with: {lead['service']}",
                    f"Found: {lead['found']}",
                    f"Checked: {lead['maps']}" if lead["maps"] else "",
                ) if x)
                await state.add_company(Company(
                    name=lead["name"], domain=lead["domain"], website=lead["website"],
                    industry=lead["industry"], phone=lead["phone"],
                    location=", ".join(x for x in (lead["city"], lead["state"]) if x),
                    source=SOURCE, source_url=lead["maps"], external_id=ext, notes=notes))
                counts[lead["priority"]] += 1
                if lead["priority"] == "A":
                    lines.append(f"   A {lead['name']} ({lead['city']}): {lead['service']}")
    except Budget as e:
        lines.append(f" stopped: {e}")
    finally:
        s["farm_last"] = time.time()
        save_state(s)
    added = sum(counts.values())
    if added:
        await state.log_action("companies_imported", "rig5ive_farm", dict(counts, seen=seen))
    head = [f" farm: {len(pairs)} searches, {seen} places, {added} new leads "
            f"(A {counts['A']}, B {counts['B']}, C {counts['C']}), {skipped} known or chains",
            f" spent ${client.spent_now:.4f}; ${client.spent(datetime.now(timezone.utc).strftime('%Y-%m')):.2f}"
            f" of the monthly cap"]
    return head + lines[:15] + ([f"   ... and {len(lines) - 15} more A leads"] if len(lines) > 15 else [])


async def farm_tick(ctx) -> None:
    if os.environ.get("RIG5IVE_FARM", "").lower() == "false":
        return
    if time.time() - load_state().get("farm_last", 0) < EVERY_SECONDS:
        return
    try:
        for line in await farm(apply=True):
            logger.info("rig5ive farm:%s", line)
    except Exception as e:  # never stop the heartbeat
        logger.warning("rig5ive farm step skipped: %s", e)


def _configure_cli(parser):
    parser.add_argument("--apply", action="store_true", help="search and add (default: dry run)")
    parser.add_argument("--searches", type=int, default=SEARCHES_PER_RUN)

    def go(args):
        from sellbird.config import load_env
        load_env()
        for line in asyncio.run(farm(apply=args.apply, searches=args.searches)):
            print(line)

    return go


def install(registry) -> None:
    registry.add_tick_step("rig5ive.farm", farm_tick)
    registry.add_cli_command("rig5ive-farm", _configure_cli,
                             help="Farm local-business leads from Google Maps through treg.to")
