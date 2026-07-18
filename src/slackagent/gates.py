"""
Approval gates — human-in-the-loop approval for gated tool calls.

An operator lists tool-name patterns in AGENT_GATED_TOOLS (e.g.
`mcp__hubspot__*` to gate every write into a CRM MCP server). When the agent
tries to call a matching tool mid-turn, the wrapper posts an Approve/Deny
message into the Slack thread and blocks THAT tool call until someone in
AGENT_APPROVERS decides — or the wait times out, which denies. A denial (or
timeout) is not a crash: the model receives the reason and can explain itself,
adjust, or continue with other work.

Mechanism: a Claude Agent SDK PreToolUse hook, which fires for every tool call
regardless of permission_mode — including the wrapper's default
`bypassPermissions` (the SDK's own docs recommend exactly this for gating).
This module stays SDK-import-free: the hook callback built here speaks the
SDK's dict contract (PreToolUseHookInput in, hookSpecificOutput out) but is a
plain async function; engines/claude_code.py wraps it in the SDK's HookMatcher
(the native engine calls tool_gate directly from its own tool dispatch).

Same-process bridge (ported from slack-marbot's GateRegistry): the awaiting
turn parks on an asyncio.Future keyed by gate_id; the Slack button handler
resolves it. Gates deliberately do NOT persist across restarts — the gate
blocks *inside* a live SDK turn, and that turn dies with the process, so there
is nothing a persisted gate row could resume. A button on a pre-restart
message simply reports the gate as no longer active.
"""

from __future__ import annotations

import asyncio
import fnmatch
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


@dataclass(frozen=True)
class Decision:
    """The human's verdict on one gated tool call."""

    approved: bool
    by: str | None = None  # Slack user id of the decider; None for timeouts
    reason: str = ""       # fed back to the model as the permission reason


@dataclass
class PendingGate:
    """One gate currently waiting on a human, for lookups and !status."""

    gate_id: str
    tool: str
    detail: str = ""
    channel: str = ""
    message_ts: str | None = None
    requested_by: str | None = None
    created_at: float = field(default_factory=time.time)


# The listener-side callback that runs one full Slack approval round-trip for
# an already-matched (gated) tool call. Must not raise for normal denials —
# an exception is treated as a failure of the approval flow itself (deny).
ToolGate = Callable[[str, dict], Awaitable[Decision]]


def new_gate_id() -> str:
    return uuid.uuid4().hex[:12]


def _bare_pattern(entry: str) -> str:
    """Drop a Claude-style `(spec)` suffix: `Bash(rm:*)` → `Bash`.

    AGENT_* tool lists share one syntax, and AGENT_DISALLOWED/ALLOWED strip
    specifiers (tools._bare_name) because they pass through to the SDK on the
    Claude engine. Gate patterns must strip them too — otherwise
    `AGENT_GATED_TOOLS=Bash(*)` would fnmatch against the name `Bash`, miss,
    and silently gate NOTHING. On this engine the specifier gates the whole
    tool (coarser than Claude's arg-level rules — documented in the README).
    """
    return entry.split("(", 1)[0].strip()


def tool_is_gated(tool_name: str, patterns: tuple[str, ...]) -> bool:
    """Case-sensitive fnmatch over tool names: `mcp__hubspot__*`, `Write`,
    `Bash(*)` (the `(*)` specifier is stripped — see _bare_pattern)."""
    return any(fnmatch.fnmatchcase(tool_name, _bare_pattern(p)) for p in patterns)


class GateRegistry:
    """gate_id → (Future the turn awaits, metadata the button handler reads).

    Entries are owned by the awaiting side: it registers before posting the
    Slack message and discards in a finally. resolve() only completes the
    Future — first click wins, later clicks and timeout races see done()/gone
    and report the gate as already decided.
    """

    def __init__(self) -> None:
        self._waiters: dict[str, asyncio.Future[Decision]] = {}
        self._pending: dict[str, PendingGate] = {}

    def register(self, gate: PendingGate) -> "asyncio.Future[Decision]":
        fut: asyncio.Future[Decision] = asyncio.get_running_loop().create_future()
        self._waiters[gate.gate_id] = fut
        self._pending[gate.gate_id] = gate
        return fut

    def get(self, gate_id: str) -> PendingGate | None:
        return self._pending.get(gate_id)

    def resolve(self, gate_id: str, decision: Decision) -> bool:
        """Wake the waiter. False if the gate is unknown or already decided."""
        fut = self._waiters.get(gate_id)
        if fut is None or fut.done():
            return False
        fut.set_result(decision)
        return True

    def discard(self, gate_id: str) -> None:
        self._waiters.pop(gate_id, None)
        self._pending.pop(gate_id, None)

    def __len__(self) -> int:
        return len(self._pending)


def make_gate_hook(
    gated_tools: tuple[str, ...], tool_gate: ToolGate
) -> Callable[[dict, str | None, Any], Awaitable[dict]]:
    """Build the PreToolUse hook callback (SDK dict contract, no SDK types).

    Non-gated tools return `{}` — "no opinion", the call proceeds normally.
    Gated tools block on tool_gate and map its Decision to a permissionDecision.
    A crash in the approval flow denies (fail closed): a gated tool must never
    slip through because Slack hiccuped.
    """

    async def hook(input_data: dict, tool_use_id: str | None, context: Any) -> dict:
        tool = str(input_data.get("tool_name") or "")
        if not tool_is_gated(tool, gated_tools):
            return {}
        try:
            decision = await tool_gate(tool, dict(input_data.get("tool_input") or {}))
        except Exception as exc:  # noqa: BLE001 — fail closed, whatever broke
            decision = Decision(
                approved=False,
                reason=f"approval flow failed ({type(exc).__name__}: {exc}); denying to be safe",
            )
        reason = decision.reason or (
            "approved by a human in Slack" if decision.approved
            else "denied by a human in Slack"
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow" if decision.approved else "deny",
                "permissionDecisionReason": reason,
            }
        }

    return hook
