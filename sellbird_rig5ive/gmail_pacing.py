"""Spread out Gmail message reads so a cold start doesn't hit Google's quota.

After a restart Sellbird reads every inbox message of the past week, one
``messages.get`` after another, and Google answered "Quota exceeded ... Units
per minute per user" (Dec 26), which fails the reply check and holds sending
for that cycle. This wraps ``GmailProvider._fetch`` so that reads not already
cached are spaced at least ``RIG5IVE_GMAIL_GAP`` seconds apart (default 0.25,
about 240 a minute across all Gmail inboxes), and a read Gmail refuses is tried
again after a pause (30s, then 60s) before the check gives up.

Cached messages are untouched, so a warm loop costs nothing extra. If Sellbird's
Gmail reader changes shape, this warns and leaves it alone.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

logger = logging.getLogger("sellbird.rig5ive")

RETRY_WAITS = (30, 60)
_state = {"last": 0.0, "lock": None, "loop": None}


def _gap() -> float:
    try:
        return max(0.0, float(os.environ.get("RIG5IVE_GMAIL_GAP", "0.25")))
    except ValueError:
        return 0.25


async def _wait_turn() -> None:
    loop = asyncio.get_running_loop()
    if _state["loop"] is not loop:  # a lock belongs to one event loop
        _state["lock"], _state["loop"] = asyncio.Lock(), loop
    async with _state["lock"]:
        delay = _state["last"] + _gap() - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        _state["last"] = time.monotonic()


def install(registry=None) -> None:
    try:
        from sellbird.integrations.gmail import GmailError, GmailProvider
    except ImportError as e:
        logger.warning("rig5ive gmail pacing not installed: %s", e)
        return
    original = getattr(GmailProvider, "_fetch", None)
    if original is None or not hasattr(GmailProvider, "__init__"):
        logger.warning("rig5ive gmail pacing not installed: GmailProvider._fetch is gone")
        return
    if getattr(original, "_rig5ive", False):
        return

    async def paced_fetch(self, msg_id, where):
        cache = getattr(self, "_read_cache", None)
        if isinstance(cache, dict) and msg_id in cache:
            return await original(self, msg_id, where)
        for attempt, wait in enumerate((0, *RETRY_WAITS)):
            if wait:
                logger.info("rig5ive gmail pacing: Gmail refused message %s, retrying in %ss",
                            msg_id, wait)
                await asyncio.sleep(wait)
            await _wait_turn()
            try:
                return await original(self, msg_id, where)
            except GmailError as e:
                if "could not read message" not in str(e) or attempt == len(RETRY_WAITS):
                    raise
        raise AssertionError("unreachable")

    paced_fetch._rig5ive = True
    paced_fetch.__wrapped__ = original
    GmailProvider._fetch = paced_fetch
