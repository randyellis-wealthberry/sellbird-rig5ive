"""Draft only for addresses Sellbird will actually send to.

Sellbird's writer drafts for "verified" and "risky" (catch-all) addresses, but
with ``channels.email.send_to_risky: false`` the send gate blocks every risky
one, so those drafts wait in the Outbox and can never go out. This makes the
writer, and the heartbeat's count of people waiting for a draft, follow the
send rule: risky addresses are drafted for only when send_to_risky is on.

``sellbird rig5ive-risky [--apply]`` clears what was already drafted for risky
addresses: their drafts still waiting for review are rejected. Their status is
left as it is, so the writer doesn't draft them again; nothing re-checks a
catch-all address, and a 'new' person Sellbird can't write for would count
against its "found people but none emailable" prospecting check. Nothing sent
or approved is touched.
"""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger("sellbird.rig5ive")


def _sendable_statuses() -> tuple[str, ...]:
    try:
        from sellbird.config import load_config
        email = getattr(getattr(load_config(), "channels", None), "email", None)
        risky = bool(getattr(email, "send_to_risky", False))
    except Exception as e:  # unreadable config: keep Sellbird's own rule
        logger.warning("rig5ive: could not read send_to_risky (%s); drafting rule unchanged", e)
        return ("verified", "risky")
    return ("verified", "risky") if risky else ("verified",)


def install(registry=None) -> None:
    import sellbird.state as state_mod
    statuses = _sendable_statuses()
    state_mod.WRITABLE_EMAIL_STATUSES = statuses
    try:
        import sellbird.agents.writer as writer_mod
        writer_mod.WRITABLE_EMAIL_STATUSES = statuses
    except Exception as e:
        logger.warning("rig5ive: writer not patched for sendable statuses: %s", e)
    if registry is not None:
        registry.add_cli_command("rig5ive-risky", _configure_cli,
                                 help="Reject waiting drafts to risky addresses")


async def clear_risky(apply: bool) -> list[str]:
    from sellbird.state import StateManager
    if "risky" in _sendable_statuses():
        return [" send_to_risky is on: risky drafts can go out, nothing to clear"]
    state = StateManager()
    await state.init_db()
    async with state._connect() as db:  # noqa: SLF001
        async with db.execute(
            "SELECT o.id FROM outbox o JOIN prospects p ON p.id = o.prospect_id "
            "WHERE o.status = 'pending_review' AND p.email_status = 'risky' "
            "AND o.kind = 'sequence'") as cur:
            items = [r[0] for r in await cur.fetchall()]
    if apply:
        for item in items:
            await state.reject_outbox_item(item)
        await state.log_action("outbox_rejected", "rig5ive_risky",
                               {"drafts": len(items)})
    return [f" {len(items)} waiting drafts to risky (catch-all) addresses rejected"]


def _configure_cli(parser):
    parser.add_argument("--apply", action="store_true", help="make the changes (default: dry run)")

    def go(args):
        print(f"risky{'' if args.apply else ' (dry run)'}:")
        for line in asyncio.run(clear_risky(args.apply)):
            print(line)

    return go
