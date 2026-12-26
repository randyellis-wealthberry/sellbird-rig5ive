"""Each lead's own service in email 1.

Sellbird's writer ends every first email with one offer from the config
(``product.offer.entry``). Leads that the GetLeads import matched to a service
carry it as the first line of their research notes, ``Offer: <service>``. This
patch makes email 1 name that service as the fix for what was found, and still
end with the configured free offer (the audit link) as the one ask.

- Personal emails: the prospect's own ``Offer:`` line.
- A sequence template for a batch: used only when every prospect in the batch
  has the same ``Offer:`` line; otherwise the stock offer.
- Leads without the line get exactly the stock text.

It patches ``sellbird.agents.writer`` at install time and changes nothing if
the writer's shape changes (it logs a warning instead).
"""

from __future__ import annotations

import contextvars
import functools
import logging

logger = logging.getLogger("sellbird.rig5ive")

OFFER_PREFIX = "Offer:"
_service: contextvars.ContextVar[str] = contextvars.ContextVar("rig5ive_lead_service", default="")


def lead_service(prospect) -> str:
    """The service from the first ``Offer:`` line of a prospect's research notes."""
    for line in (getattr(prospect, "personalization_notes", "") or "").splitlines():
        line = line.strip()
        if line.startswith(OFFER_PREFIX):
            return line[len(OFFER_PREFIX):].strip()
    return ""


def service_block(stock: str, service: str) -> str:
    """The stock offer text with the lead's service put ahead of it."""
    if not service or "YOUR OFFER: none set" in stock:
        return stock
    return (
        f"\n\nSERVICE THAT FITS THIS LEAD: {service}\n"
        "What you found about them points to this Rig5ive service. In email 1, name it once,\n"
        "in a few plain words, as what fixes the problem you found. Use only its name and\n"
        "the words after the colon as written: don't describe features, prices or results\n"
        "it doesn't state. Then make the offer below the one ask."
        + stock
    )


def install(registry=None) -> bool:
    try:
        from sellbird.agents import writer as w
        stock_block = w.offer_block
        personal = w.Writer._write_personal_email
        sequence = w.Writer._write_sequence
    except (ImportError, AttributeError) as e:
        logger.warning("rig5ive lead offer not installed, writer changed: %s", e)
        return False
    if getattr(stock_block, "_rig5ive", False):
        return True  # already patched

    @functools.wraps(stock_block)
    def offer_block(config) -> str:
        return service_block(stock_block(config), _service.get())

    offer_block._rig5ive = True  # type: ignore[attr-defined]

    @functools.wraps(personal)
    async def write_personal_email(self, prospect):
        token = _service.set(lead_service(prospect))
        try:
            return await personal(self, prospect)
        finally:
            _service.reset(token)

    @functools.wraps(sequence)
    async def write_sequence(self, prospects):
        found = {lead_service(p) for p in prospects}
        token = _service.set(found.pop() if len(found) == 1 else "")
        try:
            return await sequence(self, prospects)
        finally:
            _service.reset(token)

    w.offer_block = offer_block
    w.Writer._write_personal_email = write_personal_email
    w.Writer._write_sequence = write_sequence
    return True
