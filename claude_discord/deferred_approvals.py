"""Deferred tool approvals: stop waiting for an answer, but keep the card open.

A permission card can wait for hours (``CCDB_PERMISSION_TIMEOUT_SECONDS``), and
for as long as it waits the CLI is blocked: the thread takes no further work and
messages sent to it pile up behind the unanswered card. An unattended turn that
asks for approval at night holds its thread until morning.

With ``CCDB_PERMISSION_DEFER_SECONDS`` set, the wait is split in two:

1. For the first *defer* seconds the card behaves as before.
2. After that the CLI is told the tool was put on hold (a denial with an
   explanatory message), so the turn can record what it was waiting for and
   finish. The card stays open for the full permission timeout.
3. When someone presses Allow later, the exact request is granted once and the
   thread is resumed with a message asking it to run the operation again. The
   rerun's permission request matches the grant and is approved without a new
   card. Deny, or no answer at all, simply closes the card.

Grants live in memory: a bot restart drops them, and the rerun then asks again,
which fails closed.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "DEFERRED_MESSAGE",
    "GRANT_TTL_SECONDS",
    "build_resume_prompt",
    "consume_grant",
    "defer_seconds",
    "grant_once",
    "resume_after_approval",
    "set_resume_handler",
]

#: What the CLI is told when an unanswered request is put on hold.
DEFERRED_MESSAGE = (
    "Put on hold: nobody has answered this approval request yet. Do NOT retry it "
    "and do not try a workaround that needs the same approval. Write down what "
    "you were about to do and why it needs approval, then finish this turn and "
    "move on. The approval card stays open; if it is approved later, this thread "
    "will be resumed with a message asking you to run the same operation again."
)

#: How long a late approval stays usable for the rerun.
GRANT_TTL_SECONDS = 3600.0

#: Tool input keys that describe a call rather than define it. A rerun may
#: reword them without becoming a different operation.
_COSMETIC_KEYS = frozenset({"description"})

ResumeHandler = Callable[[int, str], Awaitable[None]]

_grants: dict[tuple[int, str, str], float] = {}
_resume_handler: ResumeHandler | None = None


def defer_seconds() -> float:
    """``CCDB_PERMISSION_DEFER_SECONDS``; 0 (the default) keeps the old blocking wait."""
    raw = os.getenv("CCDB_PERMISSION_DEFER_SECONDS", "").strip()
    try:
        value = float(raw) if raw else 0.0
    except ValueError:
        logger.warning("CCDB_PERMISSION_DEFER_SECONDS is not a number; deferral disabled")
        return 0.0
    return value if value > 0 else 0.0


def _fingerprint(tool_input: dict[str, Any]) -> str:
    core = {k: v for k, v in tool_input.items() if k not in _COSMETIC_KEYS}
    return json.dumps(core, sort_keys=True, ensure_ascii=False, default=str)


def grant_once(thread_key: int, tool_name: str, tool_input: dict[str, Any]) -> None:
    """Approve the next identical request in *thread_key*, within the grant TTL."""
    _prune()
    _grants[(int(thread_key), tool_name, _fingerprint(tool_input))] = (
        time.monotonic() + GRANT_TTL_SECONDS
    )


def consume_grant(thread_key: int, tool_name: str, tool_input: dict[str, Any]) -> bool:
    """True, once, if this exact request was approved after being put on hold."""
    _prune()
    return _grants.pop((int(thread_key), tool_name, _fingerprint(tool_input)), None) is not None


def _prune() -> None:
    now = time.monotonic()
    for key in [k for k, expiry in _grants.items() if expiry <= now]:
        del _grants[key]


def build_resume_prompt(tool_name: str, formatted_input: str) -> str:
    """The message that resumes a thread after a late approval."""
    return (
        "✅ [承認済み] 保留になっていた操作が承認されました。\n"
        f"Tool: {tool_name}\n```\n{formatted_input}\n```\n"
        "保留にした作業の続きとして、この操作を同じ入力のまま実行してください "
        "(同じ入力なら承認済みとして通ります。有効期限 1 時間・1 回だけ)。"
        "保留した後で状況が変わっていたら、実行する前に確かめてください。"
    )


def set_resume_handler(handler: ResumeHandler | None) -> None:
    """Register how a thread is resumed (the Discord chat cog sets this)."""
    global _resume_handler
    _resume_handler = handler


async def resume_after_approval(thread_key: int, text: str) -> bool:
    """Start a new turn in *thread_key* with *text*. False when nobody can."""
    if _resume_handler is None:
        logger.warning("Late approval for thread %s, but no resume handler is set", thread_key)
        return False
    await _resume_handler(int(thread_key), text)
    return True


def _reset_for_tests() -> None:
    _grants.clear()
    set_resume_handler(None)
