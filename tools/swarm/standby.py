"""Standby / informational-post classification (anti-loop, context hygiene).

DeepSeek Harness persists every turn it runs.  A wake that can only produce
"I'm standing by" is therefore not free: it lands in the worker's session log
and invites yet another wake from peers.  We cannot intercept DSH's session
writer -- and must not patch DSH -- so the swarm layer prevents these turns
*before* DSH is launched:

* the ticker only wakes the watcher when room state actually changed;
* posts that carry a ``[STANDBY]`` note (or that are plainly an idle/ack
  reply) are recorded as out-of-band worker status instead of being posted;
* purely informational posts (acknowledgements, "steered/tutored" receipts)
  never wake their @mentions.

The runtime state (dashboard / ``sf swarm status``) still shows who is on
standby and what they are waiting for.
"""

from __future__ import annotations

import re

STANDBY_TAGS = ("[standby]", "@standby")

# Deliverables and directives are real work, never standby.
_NEVER_STANDBY = (
    "[done]",
    "[blocked]",
    "[error]",
    "[verified]",
    "[tutor]",
    "[alert]",
    "[info]",
    "[req:",
    "[release:",
)

_STANDBY_PREFIXES = (
    "standing by",
    "standing ready",
    "waiting on",
    "waiting for",
    "no action needed",
    "no action required",
    "nothing to do",
    "all healthy",
    "no issues",
    "no changes",
    "no change",
    "no new action",
    "idle",
    "acknowledged",
    "ack ",
    "ack:",
    "ack,",
    "noted",
    "received",
)

# Informational receipts: fine to show on the board, but must not wake peers.
_INFO_PREFIXES = (
    "acknowledged",
    "ack ",
    "ack:",
    "ack,",
    "noted",
    "received",
    "steered",
    "tutored",
    "fyi",
    "status:",
    "status ",
    "confirming",
    "thanks",
    "thank you",
)


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


_DIRECTIVE_HINTS = (
    " please",
    "please ",
    " need ",
    " needs ",
    "can you",
    "could you",
    " you must",
    "action required",
    "todo:",
    "re-run",
    "rerun",
)


def _has_directive(low: str) -> bool:
    """True when the text asks someone to do something (never classify as idle)."""
    return "?" in low or any(hint in low for hint in _DIRECTIVE_HINTS)


def standby_note(text: str | None) -> str:
    """Return the human-readable note carried by a standby reply."""
    clean = _norm(text)
    low = clean.lower()
    for tag in STANDBY_TAGS:
        if low.startswith(tag):
            clean = clean[len(tag) :].lstrip(" :\u2014-\t")
            break
    return clean[:240]


def is_standby_text(text: str | None) -> bool:
    """True for explicit ``[STANDBY]`` notes and plain idle/ack replies."""
    raw = (text or "").strip()
    if not raw:
        return False
    low = _norm(raw).lower()
    if low.startswith(STANDBY_TAGS):
        return True
    if any(tag in low for tag in _NEVER_STANDBY):
        return False
    if _has_directive(low):
        return False
    if len(low) > 320:
        return False
    if low.startswith(_STANDBY_PREFIXES):
        return True
    # A short reply that is only an idle phrase (e.g. "All good, standing by.").
    return len(low) <= 160 and any(
        phrase in low
        for phrase in ("standing by", "no action needed", "no issues", "nothing to do")
    )


def is_info_only_text(text: str | None) -> bool:
    """True for status/ack receipts that should never wake their mentions."""
    low = _norm(text).lower()
    if not low:
        return False
    if any(tag in low for tag in ("[tutor]", "[alert]", "[req:", "[release:gpu]", "[release:cpu]", "[done]", "[blocked]")):
        return False
    if _has_directive(low):
        return False
    return low.startswith(_INFO_PREFIXES)
