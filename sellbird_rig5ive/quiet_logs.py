"""Drop one log warning that is not a problem.

Sellbird's writer prompt (prompts/writer.md) lists the merge fields the model may
put in a sequence template, written as {{first_name}}, {{company}} and {{title}}.
Sellbird's prompt loader warns about any {{...}} left after filling, so every
draft logged "Prompt 'writer' has unfilled variables" although those three are
meant to stay. This filter drops exactly that warning, when the leftovers are
only those merge fields; any other leftover variable is still reported.
"""

from __future__ import annotations

import logging
import re

MERGE_FIELDS = {"first_name", "company", "title", "last_name"}
_PATTERN = re.compile(r"Prompt '(\w+)' has unfilled variables: \[(.*)\]")


class _MergeFieldFilter(logging.Filter):
    _rig5ive = True

    def filter(self, record: logging.LogRecord) -> bool:
        m = _PATTERN.match(record.getMessage())
        if not m:
            return True
        names = set(re.findall(r"'(\w+)'", m.group(2)))
        return not (m.group(1) == "writer" and names and names <= MERGE_FIELDS)


def install(registry=None) -> None:
    log = logging.getLogger("sellbird.brain")
    if not any(getattr(f, "_rig5ive", False) for f in log.filters):
        log.addFilter(_MergeFieldFilter())
