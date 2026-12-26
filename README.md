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
