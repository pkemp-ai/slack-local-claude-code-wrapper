"""Unit tests for the approval-gate core: matching, registry, hook mapping."""

import asyncio

from slackagent.gates import (
    Decision,
    GateRegistry,
    PendingGate,
    make_gate_hook,
    tool_is_gated,
)


# ── tool_is_gated ──

def test_exact_and_wildcard_patterns():
    pats = ("mcp__hubspot__*", "Write")
    assert tool_is_gated("mcp__hubspot__update_contact", pats)
    assert tool_is_gated("Write", pats)
    assert not tool_is_gated("mcp__notion__search", pats)
    assert not tool_is_gated("WebSearch", pats)


def test_matching_is_case_sensitive_and_star_is_broad():
    assert not tool_is_gated("write", ("Write",))
    assert tool_is_gated("anything_at_all", ("*",))
    assert not tool_is_gated("anything", ())


def test_claude_style_specifier_patterns_still_gate():
    # AGENT_GATED_TOOLS=Bash(*) / Bash(rm:*) must gate Bash, not silently no-op:
    # the (spec) is stripped like the allow/disallow lists do.
    assert tool_is_gated("Bash", ("Bash(*)",))
    assert tool_is_gated("Bash", ("Bash(rm:*)",))
    assert tool_is_gated("Write", ("Write(*)",))
    assert not tool_is_gated("Read", ("Bash(*)",))


# ── GateRegistry ──

async def test_register_resolve_wakes_waiter():
    reg = GateRegistry()
    fut = reg.register(PendingGate(gate_id="g1", tool="Write"))
    assert len(reg) == 1
    assert reg.get("g1").tool == "Write"

    assert reg.resolve("g1", Decision(approved=True, by="U1")) is True
    decision = await fut
    assert decision.approved and decision.by == "U1"

    # first click won; a second decision is a no-op
    assert reg.resolve("g1", Decision(approved=False)) is False
    reg.discard("g1")
    assert len(reg) == 0 and reg.get("g1") is None


async def test_resolve_unknown_gate_is_false():
    assert GateRegistry().resolve("nope", Decision(approved=True)) is False


async def test_resolve_after_timeout_cancel_is_false():
    reg = GateRegistry()
    fut = reg.register(PendingGate(gate_id="g1", tool="Bash"))
    try:
        await asyncio.wait_for(fut, timeout=0.01)
    except asyncio.TimeoutError:
        pass
    # wait_for cancelled the future — a late click must not blow up
    assert reg.resolve("g1", Decision(approved=True, by="U1")) is False


# ── make_gate_hook ──

def _pre_tool_input(tool, tool_input=None):
    return {"hook_event_name": "PreToolUse", "tool_name": tool,
            "tool_input": tool_input or {}, "tool_use_id": "t1"}


async def test_hook_ignores_non_gated_tools():
    async def gate(tool, tool_input):  # pragma: no cover - must not be called
        raise AssertionError("gate called for non-gated tool")

    hook = make_gate_hook(("mcp__crm__*",), gate)
    assert await hook(_pre_tool_input("WebSearch"), "t1", None) == {}


async def test_hook_maps_approval_to_allow():
    async def gate(tool, tool_input):
        assert tool == "mcp__crm__update"
        assert tool_input == {"id": 7}
        return Decision(approved=True, by="U1", reason="approved by Slack user U1")

    hook = make_gate_hook(("mcp__crm__*",), gate)
    out = await hook(_pre_tool_input("mcp__crm__update", {"id": 7}), "t1", None)
    spec = out["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    assert spec["permissionDecision"] == "allow"
    assert "U1" in spec["permissionDecisionReason"]


async def test_hook_maps_denial_and_default_reason():
    async def gate(tool, tool_input):
        return Decision(approved=False)

    hook = make_gate_hook(("Write",), gate)
    out = await hook(_pre_tool_input("Write"), "t1", None)
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny"
    assert spec["permissionDecisionReason"]  # never empty


async def test_hook_fails_closed_on_gate_crash():
    async def gate(tool, tool_input):
        raise RuntimeError("slack is down")

    hook = make_gate_hook(("Write",), gate)
    out = await hook(_pre_tool_input("Write"), "t1", None)
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny"
    assert "slack is down" in spec["permissionDecisionReason"]
