"""Bring triaged GetLeads sheets into Sellbird without losing the triage.

``sellbird import`` keeps only email, name, title, company, phone and
LinkedIn. These sheets also carry a priority, what was found on the site, an
opening line, the service to lead with, and the city, state, website, industry
and size. This keeps all of it:

- each company goes into ``companies`` (website, domain, location, phone,
  industry, size, and the finding in ``notes``), matched by domain so a
  company Sellbird already has is reused, not duplicated;
- each person with an email goes into ``prospects`` linked to that company,
  with ``score`` from the priority, the finding and opening line in
  ``personalization_notes``, the service in ``next_step`` and how it was
  checked in ``deal_notes``. Their address is checked like any other import,
  and the never-email list and existing people are respected;
- a row with no email becomes a company only (with its phone), so Sellbird's
  backfill can look for a contact later.

A website the sheet flags ("wrong company", "do not open") is never stored, so
the backfill can't crawl the wrong business. Nobody is emailed: people land as
``new`` with lead source ``import``, exactly like ``sellbird import``.

Run with Sellbird's interpreter, dry run first:

    ~/Developer/sellbird/.venv/bin/python -m sellbird_rig5ive.getleads_import FILE.xlsx ... [--apply] [--no-check]
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import re
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"

SOURCE = "getleads"
SCORES = {"A": 90, "1": 90, "B": 70, "2": 70, "C": 50, "3": 40}
BAD_SITE = re.compile(r"\(|do not open|wrong company", re.I)

# What we found on their site -> the service to offer. First match wins.
SERVICES = {
    "beacon": "Rig5ive Beacon: get found in local search",
    "speed": "Speed-to-Lead Test",
    "handshake": "Rig5ive Handshake: send polished proposals faster",
    "teambase": "Rig5ive TeamBase: staff get answers from your own handbook",
    "scout": "Rig5ive Scout: see competitors’ price and stock changes",
    "highlights": "Rig5ive Highlights: short clips from each podcast episode",
    "website": "Website",
    "visibility": "Online Visibility Check",
}
SERVICE_RULES = [
    ("highlights", r"podcast|episode|youtube|video series"),
    ("handshake", r"bids? (are|by) hand|paper (quotes|bids|estimates)|proposals? by hand"),
    ("website", r"filler|lorem|latin text|made-up|placeholder|typo|phone-size|phone layout|"
                r"mobile layout|desktop width|broken|not secure|outdated|copyright 20(0|1)|'mysite'|"
                r"edit text|builder text|slide title|write your caption|under way|come back soon|"
                r"whole site is|one line of text|company called"),
    ("beacon", r"no website|did not (load|open)|would not (load|open)|won.t load|site (is )?down|search title|"
               r"browser tab|reviews?\b|hard to find|not on google|no google|facebook only|"
               r"parked|domain (is )?for sale|no site"),
    ("speed", r"no (online )?(quote|booking|estimate|contact|request)|online booking|voicemail|"
              r"only way to (order|reach)|call or email|no form|after.hours"),
    ("teambase", r"locations|hiring|large (staff|team)|\d{2,} (staff|employees)"),
    ("scout", r"price|pricing|stock|inventory"),
]
NEW_SERVICES = {"beacon", "handshake", "teambase", "scout", "highlights"}


def pick_service(found: str, notes: str = "", sheet_service: str = "") -> str:
    """The service key for one lead, from what was found about them. A lead the
    research already tied to one of the five new services keeps it."""
    low = sheet_service.lower()
    for key in NEW_SERVICES:
        if key in low:
            return key
    text = f"{found} {notes}".lower()
    for key, pattern in SERVICE_RULES:
        if re.search(pattern, text):
            return key
    return "visibility"


# --- reading .xlsx with the standard library ---------------------------------

def _col(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(path: Path) -> dict[str, list[list[str]]]:
    """Every sheet as rows of strings, keyed by sheet name."""
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{_NS['m']}}}t")))
        rels = {r.get("Id"): r.get("Target") for r in
                ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
        sheets = {}
        for s in ET.fromstring(z.read("xl/workbook.xml")).find("m:sheets", _NS):
            target = rels[s.get(_REL)].lstrip("/")
            target = target if target.startswith("xl/") else "xl/" + target
            rows = []
            for row in ET.fromstring(z.read(target)).iter(f"{{{_NS['m']}}}row"):
                cells = {}
                for c in row.findall("m:c", _NS):
                    v = c.find("m:v", _NS)
                    if c.get("t") == "s" and v is not None:
                        text = shared[int(v.text)]
                    elif c.get("t") == "inlineStr":
                        text = "".join(t.text or "" for t in c.iter(f"{{{_NS['m']}}}t"))
                    else:
                        text = v.text if v is not None else ""
                    cells[_col(c.get("r"))] = (text or "").strip()
                if cells:
                    rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
            sheets[s.get("name")] = rows
    return sheets


# --- turning sheet rows into one shape ---------------------------------------

def _domain(site: str) -> str:
    site = re.sub(r"^https?://", "", site.strip().lower())
    return site.split("/")[0].removeprefix("www.")


def _clean_site(raw: str) -> tuple[str, str]:
    """(website, note). A flagged address is dropped and kept as a note."""
    raw = (raw or "").strip()
    if not raw:
        return "", ""
    if BAD_SITE.search(raw):
        return "", f"Listed web address is wrong or unsafe: {raw}"
    site = raw if raw.startswith("http") else "https://" + raw
    return site, ""


def _split_name(name: str) -> tuple[str, str]:
    name = re.sub(r"^(dr\.?|mr\.?|mrs\.?|ms\.?)\s+", "", (name or "").strip(), flags=re.I)
    first, _, last = name.partition(" ")
    return first, last.strip()


def normalise(sheets: dict[str, list[list[str]]], label: str) -> list[dict]:
    """Rows from either sheet layout, as dicts with the same keys."""
    rows = sheets.get("Leads") or next(iter(sheets.values()))
    header = [h.strip() for h in rows[0]]
    out = []
    for raw in rows[1:]:
        r = {h: (raw[i] if i < len(raw) else "") for i, h in enumerate(header)}
        if not r.get("Company"):
            continue
        priority = r.get("Priority", "")
        website, site_note = _clean_site(r.get("Website", ""))
        found = r.get("What I found") or r.get("What I saw on their site", "")
        service = r.get("Service") or r.get("Rig5ive service to lead with", "")
        opener = r.get("Opening line", "")
        checked = r.get("How it was checked") or (
            f"Phone source: {r['Phone source']}" if r.get("Phone source") else "")
        title = r.get("Title", "")
        if title.lower().startswith(("confirm", "ask for")):
            checked = "; ".join(x for x in (checked, title) if x)
            title = ""
        first, last = _split_name(r.get("Contact", ""))
        out.append({
            "sheet": label, "priority": priority,
            "score": SCORES.get(priority[:1].upper(), 50),
            "company": r["Company"], "first_name": first, "last_name": last,
            "title": title, "email": (r.get("Email") or "").strip().lower(),
            "phone": r.get("Phone", ""), "linkedin_url": r.get("LinkedIn", ""),
            "city": r.get("City", ""), "state": r.get("State", ""),
            "website": website, "domain": _domain(website) if website else "",
            "industry": r.get("Industry", ""), "company_size": r.get("Staff", ""),
            "found": found, "opener": opener,
            "service": SERVICES[pick_service(found, r.get("Notes", ""), service)],
            "sheet_service": service,
            "checked": checked, "site_note": site_note,
            "sheet_notes": r.get("Notes", ""),
        })
    return out


def _company_notes(p: dict) -> str:
    contact = " ".join(x for x in (p["first_name"], p["last_name"]) if x)
    if contact and p["title"]:
        contact += f", {p['title']}"
    parts = [f"GetLeads ({p['sheet']}), priority {p['priority']}",
             f"Lead with: {p['service']}" if p["service"] else "",
             f"Found: {p['found']}" if p["found"] else "",
             f"Opening line: {p['opener']}" if p["opener"] else "",
             f"Contact: {contact}" if contact else "",
             p["site_note"], p["checked"]]
    return "\n".join(x for x in parts if x)


def _personal_notes(p: dict) -> str:
    parts = [f"Offer: {p['service']}" if p.get("service") else "",
             p["found"], f"Opening line: {p['opener']}" if p["opener"] else ""]
    return "\n".join(x for x in parts if x)


# --- writing into Sellbird ----------------------------------------------------

async def run(people: list[dict], *, apply: bool, check_addresses: bool) -> dict:
    from sellbird.config import load_env
    from sellbird.integrations.email_finder import verify_published_address
    from sellbird.models.company import Company
    from sellbird.models.prospect import COMPANY_INBOX_SOURCE, Prospect
    from sellbird.state import StateManager

    state = StateManager()
    await state.init_db()
    env = load_env()
    report = {k: [] for k in ("added", "already_here", "never_email", "invalid",
                              "company_only", "company_reused")}
    blocked = await state.suppressed_among([p["email"] for p in people if p["email"]])
    seen_emails: set[str] = set()

    for p in people:
        who = f"{p['company']} ({p['first_name']} {p['last_name']})".replace(" ( )", "").strip()
        existing = await state.get_company_by_domain(p["domain"]) if p["domain"] else None
        if existing:
            report["company_reused"].append(p["company"])
            if apply and "GetLeads (" not in (existing.notes or ""):
                async with state._connect() as db:  # noqa: SLF001
                    await db.execute(
                        "UPDATE companies SET notes = TRIM(COALESCE(notes, '') || char(10) || ?) "
                        "WHERE id = ?", (_company_notes(p), existing.id))
                    await db.commit()
        company_id = existing.id if existing else ""
        if apply and not existing:
            company_id = await state.add_company(Company(
                name=p["company"], domain=p["domain"], website=p["website"],
                industry=p["industry"], company_size=p["company_size"],
                location=", ".join(x for x in (p["city"], p["state"]) if x),
                phone=p["phone"], source=SOURCE, source_url=p["website"],
                external_id="" if p["domain"] else f"getleads:{p['company'].lower()}",
                notes=_company_notes(p)))

        if not p["email"]:
            report["company_only"].append(f"{who}, {p['phone'] or 'no phone'}")
            continue
        if p["email"] in seen_emails:
            continue
        seen_emails.add(p["email"])
        if p["email"] in blocked:
            report["never_email"].append(who)
            continue
        if await state.get_prospect_by_email(p["email"]) is not None:
            report["already_here"].append(f"{who} <{p['email']}>")
            continue

        status = "guess"
        if apply and check_addresses:
            status = await verify_published_address(p["email"], env) or "guess"
        if status == "invalid":
            report["invalid"].append(f"{who} <{p['email']}>")
            continue
        if not apply:
            report["added"].append(f"{who} <{p['email']}>")
            continue

        named = bool(p["first_name"])
        prospect = Prospect(
            company_id=company_id, first_name=p["first_name"], last_name=p["last_name"],
            email=p["email"], email_status=status, email_verified=status == "verified",
            phone=p["phone"], linkedin_url=p["linkedin_url"],
            title=p["title"] or ("Contact" if named else "General inbox"),
            source=SOURCE if named else COMPANY_INBOX_SOURCE, source_url=p["website"],
            score=p["score"], personalization_notes=_personal_notes(p),
            company=p["company"], industry=p["industry"], company_size=p["company_size"])
        prospect_id = await state.add_prospect(prospect, lead_source="import")
        async with state._connect() as db:  # noqa: SLF001 - no public setter for these
            await db.execute(
                "UPDATE prospects SET next_step = ?, deal_notes = ? WHERE id = ?",
                (f"Lead with {p['service']}" if p["service"] else "",
                 _company_notes(p), prospect_id))
            await db.commit()
        report["added"].append(f"{who} <{p['email']}> [{status}]")

    if apply and report["added"]:
        await state.log_action("people_imported", "getleads_import",
                               {k: len(v) for k, v in report.items() if v})
    return report


async def recheck_guesses() -> dict:
    """Check again every imported GetLeads address still marked 'guess'.

    Sellbird never re-checks a guess by itself, and a guess is never sent to.
    Run this once the verifier has credits again.
    """
    from sellbird.config import load_env
    from sellbird.integrations.email_finder import verify_published_address
    from sellbird.state import StateManager

    state = StateManager()
    await state.init_db()
    env = load_env()
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT id, email FROM prospects WHERE email_status = 'guess' "
            "AND deal_notes LIKE 'GetLeads (%'") as cur:
            rows = await cur.fetchall()
    counts: dict[str, int] = {}
    for prospect_id, email in rows:
        status = await verify_published_address(email, env) or "guess"
        counts[status] = counts.get(status, 0) + 1
        if status != "guess":
            await state.update_prospect_email(prospect_id, email, status)
    return counts


def _swap_line(text: str, prefix: str, line: str, *, first: bool = False) -> str:
    """Replace the line starting with prefix, or add it (at the top if first)."""
    lines = [x for x in (text or "").split("\n") if not x.startswith(prefix)]
    if first:
        lines.insert(0, line)
    else:
        lines.insert(min(1, len(lines)), line)
    return "\n".join(x for x in lines if x.strip())


async def retag(people: list[dict], *, apply: bool) -> dict:
    """Set the service on already-imported people and companies from the rules."""
    from sellbird.state import StateManager
    state = StateManager()
    await state.init_db()
    done = {"people": 0, "companies": 0, "missing": []}
    async with state._connect() as db:  # noqa: SLF001
        for p in people:
            if p["domain"]:
                cur = await db.execute("SELECT id, notes FROM companies WHERE domain = ?", (p["domain"],))
            else:
                cur = await db.execute("SELECT id, notes FROM companies WHERE external_id = ?",
                                       (f"getleads:{p['company'].lower()}",))
            row = await cur.fetchone()
            if not row:
                done["missing"].append(p["company"])
                continue
            notes = _swap_line(row[1], "Lead with:", f"Lead with: {p['service']}")
            if apply:
                await db.execute("UPDATE companies SET notes = ? WHERE id = ?", (notes, row[0]))
            done["companies"] += 1
            if not p["email"]:
                continue
            cur = await db.execute(
                "SELECT id, personalization_notes, deal_notes FROM prospects "
                "WHERE email = ? AND deal_notes LIKE 'GetLeads (%'", (p["email"],))
            pr = await cur.fetchone()
            if not pr:
                continue
            if apply:
                await db.execute(
                    "UPDATE prospects SET personalization_notes = ?, deal_notes = ?, next_step = ? "
                    "WHERE id = ?",
                    (_swap_line(pr[1], "Offer:", f"Offer: {p['service']}", first=True),
                     _swap_line(pr[2], "Lead with:", f"Lead with: {p['service']}"),
                     f"Lead with {p['service']}", pr[0]))
            done["people"] += 1
        if apply:
            await db.commit()
    return done


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="*", type=Path)
    ap.add_argument("--apply", action="store_true", help="Write to Sellbird (default: dry run)")
    ap.add_argument("--no-check", action="store_true", help="Skip the address check")
    ap.add_argument("--csv", type=Path, help="Also write the normalised rows here")
    ap.add_argument("--recheck-guesses", action="store_true",
                    help="Re-check imported GetLeads addresses still marked 'guess'")
    ap.add_argument("--retag", action="store_true",
                    help="Re-set the service on people already imported from these files")
    args = ap.parse_args(argv)
    if args.recheck_guesses:
        print(f"\n  Re-checked: {asyncio.run(recheck_guesses())}")
        return
    if not args.files:
        ap.error("give one or more .xlsx files, or --recheck-guesses")

    people = []
    for f in args.files:
        people += normalise(read_xlsx(f), f.stem)
    if args.retag:
        print(f"\n  {'Re-tagged' if args.apply else 'Dry run'}: {asyncio.run(retag(people, apply=args.apply))}")
        return
    if args.csv:
        with args.csv.open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(people[0]))
            w.writeheader()
            w.writerows(people)
    report = asyncio.run(run(people, apply=args.apply, check_addresses=not args.no_check))
    print(f"\n  {'Imported' if args.apply else 'Dry run'}: {len(people)} rows read")
    for key, items in report.items():
        print(f"  {key}: {len(items)}")
        if key != "added" or len(items) <= 10:
            for item in items:
                print(f"      {item}")


if __name__ == "__main__":
    sys.exit(main())
