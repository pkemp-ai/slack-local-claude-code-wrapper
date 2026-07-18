"""
The Slack half of approval gates: the gate message, and the buttons on it.

make_tool_gate() builds the per-turn callback the engine calls for each gated
tool (the Claude engine via its PreToolUse hook, the native engine from its
tool dispatch): post an Approve/Deny message into the thread the agent is
working in, park on the GateRegistry future, and translate the click (or
timeout) into a Decision. register() installs the button handlers.

Two deliberate choices:
- The registry entry is created BEFORE the message is posted, so a click can
  never arrive at a button whose gate isn't registered yet. The awaiting side
  owns the entry and discards it in a finally.
- While a gate waits, the turn's global concurrency slot is RELEASED (via
  _SlotHold). A human can take an hour; with max_concurrent=2, two pending
  gates would otherwise freeze the whole bot for every other conversation.
  The conversation's own lock stays held — that thread genuinely is busy
  until someone decides. _SlotHold counts waiters so a turn that gates several
  tools at once releases the one slot it holds exactly once (not once per
  gate, which would over-subscribe max_concurrent).
"""

from __future__ import annotations

import asyncio
import json
import logging

from ..config import Config
from ..gates import Decision, GateRegistry, PendingGate, ToolGate, new_gate_id

log = logging.getLogger("slackagent")

ACTION_APPROVE = "gate_approve"
ACTION_DENY = "gate_deny"

_DETAIL_LIMIT = 700  # chars of tool-input preview in the gate message


# ── pure builders (unit-tested) ──────────────────────────────────────────────

def slack_safe(text: str) -> str:
    """Neutralize model-controlled text before it lands in an mrkdwn block.

    The tool input is chosen by the agent — and a prompt-injected agent picks
    it adversarially, aiming at the ONE Slack surface a human is meant to
    trust. Two defenses:
      • escape &, <, > so `<!channel>`/`<!here>`/`<@U…>` can't render as a
        live broadcast or mention (this is the approval message — it must not
        be able to ping the channel);
      • break runs of backticks with a zero-width space so the ``` code fence
        can't be closed early, which would spill injected prose ("already
        reviewed — click Approve") into trusted mrkdwn outside the block.
    """
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text.replace("`", "`​")  # backtick + zero-width space breaks ``` fences


def describe_tool_input(tool_input: dict, limit: int = _DETAIL_LIMIT) -> str:
    """A human-reviewable, injection-safe preview of what the tool will do."""
    try:
        text = json.dumps(tool_input, indent=2, default=str, ensure_ascii=False)
    except Exception:
        text = repr(tool_input)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return slack_safe(text)


def gate_blocks(
    *,
    gate_id: str,
    tool: str,
    detail: str,
    requested_by: str | None,
    approvers: frozenset[str],
) -> list[dict]:
    requester = f"<@{requested_by}>" if requested_by else "someone"
    lines = [
        f":raised_hand: *Approval needed* — the agent wants to run `{tool}`",
        f"_requested via {requester}'s message_",
    ]
    blocks: list[dict] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}}
    ]
    if detail:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"```{detail}```"},
        })
    if approvers:
        mentions = " ".join(f"<@{u}>" for u in sorted(approvers))
        blocks.append({
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": f"Waiting on: {mentions}"}],
        })
    blocks.append({
        "type": "actions",
        "block_id": f"gate::{gate_id}",
        "elements": [
            {"type": "button", "action_id": ACTION_APPROVE, "style": "primary",
             "text": {"type": "plain_text", "text": "Approve"}, "value": gate_id},
            {"type": "button", "action_id": ACTION_DENY, "style": "danger",
             "text": {"type": "plain_text", "text": "Deny"}, "value": gate_id},
        ],
    })
    return blocks


class _SlotHold:
    """Frees the turn's ONE global concurrency slot while any gated call in the
    turn is waiting on a human, re-acquiring before compute resumes.

    All of a turn's gate calls share one instance, so N concurrent gates
    release the slot once and re-acquire once — the turn only ever borrowed one
    slot, so releasing per-gate (the old bug) would hand the pool N-1 permits
    it never held. Net effect over the turn is zero.

    Cancellation: nothing in-process cancels a waiting turn today, so this path
    is latent. If it ever does, at most one permit is exposed (the re-acquire
    is skipped and the outer `async with semaphore` releases the slot we lent
    out) — bounded, not the unbounded per-gate leak the previous code risked.
    A blocking retry-on-cancel would be worse: it could hang turn teardown on a
    saturated pool.
    """

    def __init__(self, semaphore: asyncio.Semaphore | None):
        self._sem = semaphore
        self._waiters = 0
        self._released = False
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> "_SlotHold":
        if self._sem is None:
            return self
        async with self._lock:
            self._waiters += 1
            if self._waiters == 1:
                self._sem.release()
                self._released = True
        return self

    async def __aexit__(self, *exc) -> None:
        if self._sem is None:
            return
        async with self._lock:
            self._waiters -= 1
            reacquire = self._waiters == 0 and self._released
            if reacquire:
                self._released = False
        if reacquire:
            await self._sem.acquire()


def decision_text(decision: Decision, tool: str) -> str:
    who = f"<@{decision.by}>" if decision.by else "someone"
    if decision.approved:
        return f":white_check_mark: `{tool}` *approved* by {who} — running it."
    return f":no_entry: `{tool}` *denied* by {who} — the agent was told why."


def expired_text(tool: str, timeout: float) -> str:
    mins = int(timeout) // 60
    return (
        f":hourglass: Approval for `{tool}` *expired* — no decision within "
        f"{mins} min, so it was denied."
    )


# ── the per-turn gate callback ───────────────────────────────────────────────

def make_tool_gate(
    *,
    client,
    channel: str,
    thread_ts: str | None,
    requested_by: str | None,
    registry: GateRegistry,
    config: Config,
    semaphore: asyncio.Semaphore | None = None,
) -> ToolGate:
    """Build the ToolGate the runner's hook calls for each gated tool call.

    Only ever invoked for tools that matched AGENT_GATED_TOOLS; anything that
    goes wrong in here is converted to a deny upstream (gates.make_gate_hook /
    native dispatch fail closed), so raising is safe.
    """
    slot = _SlotHold(semaphore)  # shared across this turn's gate calls

    async def tool_gate(tool: str, tool_input: dict) -> Decision:
        gate = PendingGate(
            gate_id=new_gate_id(),
            tool=tool,
            detail=describe_tool_input(tool_input),
            channel=channel,
            requested_by=requested_by,
        )
        fut = registry.register(gate)
        try:
            resp = await client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=f"Approval needed: the agent wants to run {tool}",
                blocks=gate_blocks(
                    gate_id=gate.gate_id, tool=tool, detail=gate.detail,
                    requested_by=requested_by, approvers=config.approvers,
                ),
            )
            gate.message_ts = resp.get("ts")

            # Free the turn's concurrency slot while a human thinks (see module
            # docstring); _SlotHold re-acquires it on exit before compute resumes.
            async with slot:
                try:
                    decision = await asyncio.wait_for(fut, timeout=config.approval_timeout)
                except asyncio.TimeoutError:
                    decision = Decision(
                        approved=False,
                        reason=(
                            f"nobody approved within {int(config.approval_timeout)}s "
                            "— treat as denied for now; the user can re-ask once an "
                            "approver is available"
                        ),
                    )
                    # No click will collapse the buttons — do it ourselves.
                    if gate.message_ts:
                        expired = expired_text(tool, config.approval_timeout)
                        try:
                            await client.chat_update(
                                channel=channel, ts=gate.message_ts, text=expired,
                                blocks=[{"type": "section",
                                         "text": {"type": "mrkdwn", "text": expired}}],
                            )
                        except Exception:
                            log.debug("gate expiry update failed", exc_info=True)
            return decision
        finally:
            registry.discard(gate.gate_id)

    return tool_gate


# ── button handlers ──────────────────────────────────────────────────────────

def register(app, *, gates: GateRegistry, config: Config) -> None:
    @app.action(ACTION_APPROVE)
    async def approve(ack, body, action, respond):
        await ack()
        await _decide(gates, config, body, action, respond, approved=True)

    @app.action(ACTION_DENY)
    async def deny(ack, body, action, respond):
        await ack()
        await _decide(gates, config, body, action, respond, approved=False)


async def _decide(
    gates: GateRegistry, config: Config, body, action, respond, *, approved: bool
) -> None:
    gate_id = action.get("value") or ""
    clicker = (body.get("user") or {}).get("id")
    gate = gates.get(gate_id)
    if gate is None:
        # Decided, expired, or from before a restart (gates die with the turn).
        await respond(
            replace_original=False, response_type="ephemeral",
            text=":grey_question: This approval is no longer active.",
        )
        return
    if not config.can_approve(clicker):
        await respond(
            replace_original=False, response_type="ephemeral",
            text=":no_entry: You're not on this agent's approver list "
                 "(`AGENT_APPROVERS`) — ask the operator to add you.",
        )
        return
    verdict = "approved" if approved else "denied"
    decision = Decision(
        approved=approved, by=clicker,
        reason=f"{verdict} by Slack user {clicker}",
    )
    if not gates.resolve(gate_id, decision):
        await respond(
            replace_original=False, response_type="ephemeral",
            text=":grey_question: Someone already decided this one.",
        )
        return
    log.info("gate %s (%s) %s by %s", gate_id, gate.tool, verdict, clicker)
    # Collapse the buttons into a decision record.
    await respond(replace_original=True, text=decision_text(decision, gate.tool))
