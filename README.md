# sellbird-rig5ive

A Sellbird extension that keeps Sellbird in step with the rig5ive.com admin, which is where every lead is worked.

- **Send rule `rig5ive.known_lead`:** before each *cold* email, Sellbird asks the admin (`POST /admin/leads/known`) whether the address already belongs to a lead someone is working, such as a website form, a nomination, a Boardy intro or a Cal.com booking. If it does, the email is cancelled. If the admin can't be reached, the email is held and retried next cycle, never sent blind. Replies are never checked.
- **`sellbird rig5ive-boardy`:** reads Boardy's emails (from `boardy@boardy.ai`, through the Composio CLI), extracts the people with Sellbird's own brain, and sends them to `POST /admin/leads/ingest`. It runs as a dry run unless you pass `--apply`.
  - Offers → `new`, intros → `contacted`, a booked call → `booked`.
  - Already-handled email ids are remembered in `data/rig5ive_boardy.json`.
  - The admin matches people across emails, so a reschedule or a follow-up never creates a second lead.
- **GetLeads sheet import (`python -m sellbird_rig5ive.getleads_import FILE.xlsx ... [--apply]`):** imports triaged lead sheets (exported from Claude Sheets) into Sellbird with their priority, finding, opening line, service, website and location, which `sellbird import` would drop. Companies are matched by domain; rows with no email become companies only; flagged websites are never stored. Dry run unless `--apply`. `--recheck-guesses` re-checks imported addresses still marked "guess" once the verifier has credits. Run with `~/Developer/sellbird/.venv/bin/python` from `~/Developer/sellbird`.
- **Optional auto-import:** set `RIG5IVE_BOARDY_IMPORT=true` and the import runs at the end of a heartbeat cycle, at most every 6 hours.

## Setup (in Sellbird's `.env`)

```
LEAD_INGEST_TOKEN=...            # same value as the rig5ive-com Vercel project
RIG5IVE_ADMIN_URL=https://rig5ive.com   # optional
RIG5IVE_BOARDY_IMPORT=true       # optional: auto-import Boardy emails
```

Install into Sellbird's virtualenv: `~/Developer/sellbird/.venv/bin/pip install -e ~/Developer/sellbird-rig5ive`, then restart `sellbird run`.
- **Lead's own service in email 1** (`lead_offer.py`): when a prospect's research notes start with `Offer: <service>` (set by the GetLeads import and `--retag`), email 1 names that service as the fix for what was found, then ends with the usual audit offer. A batch template uses it only when every prospect shares the same service. Leads without the line get the stock offer.
- **GetLeads jobs feed** (`feed.py`): the Zapier workflow "GetLeads Jobs to Sellbird" (Mondays 7am Denver) searches job posts in NM/AZ/OK/West Texas, AI-triages small local businesses, and emails JSON tagged `[sellbird-feed]` to the rig5ive.com hand-off inbox. Tick step `rig5ive.feed` (every 3h, Composio Gmail account `rig5ive`) imports them as company-only rows, then labels the email `sellbird-imported` and archives it. `sellbird rig5ive-feed [--apply]` runs it by hand; `RIG5IVE_FEED_IMPORT=false` turns it off.
- **treg.to** (`treg.py`): every 6h, verifies prospects still marked `guess` (`treg.people.email.verify`, 30/day free) and finds one decision maker for companies with a domain but no person (GetLeads lookup → treg verified email find → Anymail Finder), GetLeads/job-feed companies first. Capped by `RIG5IVE_TREG_MONTHLY_USD` (default $10, at most 1/20 of it a day); spend ledger in `data/rig5ive_treg.json`. Token from `TREG_TOKEN` or the treg CLI sign-in. `sellbird rig5ive-treg [--apply] [--status]`; `RIG5IVE_TREG=false` turns it off.
- **Gmail pacing** (`gmail_pacing.py`): wraps `GmailProvider._fetch` so uncached message reads are spaced `RIG5IVE_GMAIL_GAP` seconds apart (default 0.25), and a read Gmail refuses (per-minute quota) is retried after 30s, then 60s. Added after restarts made the cold 7-day inbox read fail the reply check.
- **Lead farm** (`farm.py`): every 6h, searches Google Maps through treg (`treg.google.serp.maps`, 30/day free) for the next 20 (business type, town) pairs in a rotation over NM and West Texas, and adds independent businesses Sellbird doesn't have yet as companies (`source = treg_maps`): no real website → Beacon (A), under 10 reviews → Beacon (B), under 4.0 stars with a recent complaint about calls or replies → Speed-to-Lead (A), otherwise Visibility Check (C). The treg contacts step then finds people for them first. `sellbird rig5ive-farm [--apply]`; `RIG5IVE_FARM=false` turns it off.
- **Enrich** (`enrich.py`): every 6h, looks up on Google Maps (treg, free daily searches) each company with emailable people but no service picked, and tags it with the farm's rules (Speed-to-Lead, Beacon or Visibility Check). A listing counts only when its website is the company's domain, or its name matches in the company's town. It also fills a missing location from the matched listing, and stores Mountain time for people in El Paso and Hudspeth County, Texas, which Sellbird would otherwise put in Central. `sellbird rig5ive-enrich [--apply]`; `RIG5IVE_ENRICH=false` turns it off. The treg contacts step now also looks for a named person at companies whose only contact is a general inbox; when it finds one, it rejects that inbox's drafts still waiting for review.
- **Quiet logs** (`quiet_logs.py`): drops the writer's "unfilled variables" warning when the only leftovers are the merge fields the prompt keeps on purpose.
