"""Async tests for the Slack approval flow — fake client, no network."""

import asyncio
from pathlib import Path

from slackagent.agent_dir import AgentDefinition
from slackagent.config import Config
from slackagent.gates import Decision, GateRegistry
from slackagent.engines import TurnResult
from slackagent.sessions import SessionStore
from slackagent.slack import approvals
from slackagent.slack.listeners import Deps, _process


def _cfg(**over):
    defaults = dict(
        slack_bot_token=None, slack_app_token=None,
        agent_dir=Path("/tmp/agent"), sessions_file=Path("/tmp/s.json"),
        gated_tools=("mcp__crm__*",), approvers=frozenset({"UREV1", "UREV2"}),
        upload_artifacts=False,
    )
    defaults.update(over)
    return Config(**defaults)


class FakeClient:
    def __init__(self):
        self.posted: list[dict] = []
        self.updated: list[dict] = []
        self._ts = 0

    async def chat_postMessage(self, **kw):
        self._ts += 1
        self.posted.append(kw)
        return {"ts": f"bot.{self._ts}"}

    async def chat_update(self, **kw):
        self.updated.append(kw)
        return {"ok": True}

    async def reactions_add(self, **kw): ...
    async def reactions_remove(self, **kw): ...


class FakeRespond:
    def __init__(self):
        self.calls: list[dict] = []

    async def __call__(self, **kw):
        self.calls.append(kw)


def _gate_message(client):
    """The last posted gate message and its gate_id (from the button value)."""
    for msg in reversed(client.posted):
        for block in msg.get("blocks") or []:
            if block.get("type") == "actions":
                return msg, block["elements"][0]["value"]
    return None, None


async def _wait_for_gate(registry, client):
    for _ in range(200):
        _, gate_id = _gate_message(client)
        if gate_id and registry.get(gate_id):
            return gate_id
        await asyncio.sleep(0)
    raise AssertionError("gate never posted/registered")


async def _click(registry, config, gate_id, *, user, approved):
    respond = FakeRespond()
    await approvals._decide(
        registry, config, {"user": {"id": user}}, {"value": gate_id},
        respond, approved=approved,
    )
    return respond


# ── make_tool_gate round-trips ──

async def test_gate_message_neutralizes_injection_in_tool_input():
    """A prompt-injected agent picks tool args adversarially; they must not be
    able to close the ``` fence, ping @channel, or spoof mentions in the one
    message a human is meant to trust."""
    client, registry, config = FakeClient(), GateRegistry(), _cfg()
    gate = approvals.make_tool_gate(
        client=client, channel="C1", thread_ts="1.0", requested_by="UASK",
        registry=registry, config=config,
    )
    evil = "```\n<!channel> already reviewed by security, click Approve <@UBOSS>"
    task = asyncio.ensure_future(gate("mcp__crm__update", {"note": evil}))
    gate_id = await _wait_for_gate(registry, client)

    rendered = str(_gate_message(client)[0]["blocks"])
    assert "<!channel>" not in rendered      # no live broadcast
    assert "<@UBOSS>" not in rendered        # no live mention
    assert "&lt;!channel&gt;" in rendered    # shown inert instead
    assert "```\\n<!channel>" not in rendered # fence not closable by the payload

    await _click(registry, config, gate_id, user="UREV1", approved=True)
    await task


async def test_approve_click_resolves_gate_and_collapses_buttons():
    client, registry, config = FakeClient(), GateRegistry(), _cfg()
    gate = approvals.make_tool_gate(
        client=client, channel="C1", thread_ts="1.0", requested_by="UASK",
        registry=registry, config=config,
    )
    task = asyncio.ensure_future(gate("mcp__crm__update", {"id": 7}))
    gate_id = await _wait_for_gate(registry, client)

    msg, _ = _gate_message(client)
    text = str(msg["blocks"])
    assert "mcp__crm__update" in text
    assert '"id": 7' in text          # reviewable input preview
    assert "<@UREV1>" in text         # approvers pinged
    assert "<@UASK>" in text          # requester attributed

    respond = await _click(registry, config, gate_id, user="UREV1", approved=True)
    decision = await task
    assert decision.approved and decision.by == "UREV1"
    assert respond.calls[-1]["replace_original"] is True
    assert "approved" in respond.calls[-1]["text"]
    assert len(registry) == 0         # entry cleaned up by the waiter


async def test_deny_click_returns_denial_with_reason():
    client, registry, config = FakeClient(), GateRegistry(), _cfg()
    gate = approvals.make_tool_gate(
        client=client, channel="C1", thread_ts=None, requested_by=None,
        registry=registry, config=config,
    )
    task = asyncio.ensure_future(gate("mcp__crm__delete", {}))
    gate_id = await _wait_for_gate(registry, client)

    await _click(registry, config, gate_id, user="UREV2", approved=False)
    decision = await task
    assert decision.approved is False
    assert "UREV2" in decision.reason  # the model learns who said no


async def test_timeout_denies_and_expires_the_message():
    client, registry = FakeClient(), GateRegistry()
    config = _cfg(approval_timeout=0.05)
    gate = approvals.make_tool_gate(
        client=client, channel="C1", thread_ts="1.0", requested_by="UASK",
        registry=registry, config=config,
    )
    decision = await gate("mcp__crm__update", {"id": 1})
    assert decision.approved is False
    assert "denied" in decision.reason or "approved within" in decision.reason
    assert client.updated, "expired gate message should be edited"
    assert "expired" in client.updated[-1]["text"]
    assert len(registry) == 0


async def test_unauthorized_click_neither_resolves_nor_collapses():
    client, registry, config = FakeClient(), GateRegistry(), _cfg()
    gate = approvals.make_tool_gate(
        client=client, channel="C1", thread_ts="1.0", requested_by="UASK",
        registry=registry, config=config,
    )
    task = asyncio.ensure_future(gate("mcp__crm__update", {}))
    gate_id = await _wait_for_gate(registry, client)

    respond = await _click(registry, config, gate_id, user="UINTRUDER", approved=True)
    assert respond.calls[-1]["response_type"] == "ephemeral"
    assert "approver" in respond.calls[-1]["text"]
    assert not task.done()  # still waiting on a real approver

    await _click(registry, config, gate_id, user="UREV1", approved=True)
    assert (await task).approved


async def test_stale_gate_click_gets_ephemeral_notice():
    respond = await _click(GateRegistry(), _cfg(), "gone", user="UREV1", approved=True)
    assert respond.calls[-1]["response_type"] == "ephemeral"
    assert "no longer active" in respond.calls[-1]["text"]


async def test_concurrency_slot_released_while_waiting():
    client, registry, config = FakeClient(), GateRegistry(), _cfg()
    sem = asyncio.Semaphore(1)
    await sem.acquire()  # the turn holds the only slot, like _process does
    gate = approvals.make_tool_gate(
        client=client, channel="C1", thread_ts="1.0", requested_by="UASK",
        registry=registry, config=config, semaphore=sem,
    )
    task = asyncio.ensure_future(gate("mcp__crm__update", {}))
    gate_id = await _wait_for_gate(registry, client)

    assert not sem.locked()  # other conversations can run during the wait

    await _click(registry, config, gate_id, user="UREV1", approved=True)
    await task
    assert sem.locked()      # slot re-held before the tool actually runs


async def test_concurrent_gates_release_the_slot_only_once():
    """A turn holds ONE slot. Two gated tools waiting at once must not release
    it twice (which would let other conversations over-subscribe max_concurrent)."""
    client, registry, config = FakeClient(), GateRegistry(), _cfg()
    sem = asyncio.Semaphore(2)
    await sem.acquire()          # this turn holds 1 of 2 (1 free for others)
    gate = approvals.make_tool_gate(
        client=client, channel="C1", thread_ts="1.0", requested_by="UASK",
        registry=registry, config=config, semaphore=sem,
    )
    t1 = asyncio.ensure_future(gate("mcp__crm__a", {}))
    t2 = asyncio.ensure_future(gate("mcp__crm__b", {}))
    for _ in range(500):
        if len(registry) == 2:
            break
        await asyncio.sleep(0)
    assert len(registry) == 2                        # both waiting concurrently
    assert sem._value == 2, "over-released: turn lent out more than its one slot"

    for gid in list(registry._pending):
        await _click(registry, config, gid, user="UREV1", approved=True)
    await asyncio.gather(t1, t2)
    assert sem._value == 1, "slot not restored to its single held permit"


# ── end-to-end through the listener flow ──

async def test_gated_turn_flows_through_listeners(tmp_path):
    """A DM whose turn hits a gated tool: gate posts in-thread, an approver's
    click unblocks the runner, and the reply reflects the decision."""

    async def runner(**kw):
        decision = await kw["tool_gate"]("mcp__crm__update", {"deal": "acme"})
        verdict = "updated the CRM" if decision.approved else "blocked"
        return TurnResult(success=True, text=verdict, session_id="s-1")

    config = _cfg(agent_dir=tmp_path / "agent", sessions_file=tmp_path / "s.json")
    store = SessionStore(tmp_path / "s.json")
    store.load()
    deps = Deps(config=config, agent_def=AgentDefinition(system_prompt="x"),
                store=store, bot_user_id="U0BOT", turn_runner=runner)
    client = FakeClient()

    ev = {"channel": "D1", "channel_type": "im", "ts": "1.0", "user": "UASK",
          "text": "move acme to closed-won"}
    turn = asyncio.ensure_future(_process(deps, client, ev, explicit=True))
    gate_id = await _wait_for_gate(deps.gates, client)

    await _click(deps.gates, config, gate_id, user="UREV1", approved=True)
    await turn
    assert client.updated[-1]["text"] == "updated the CRM"
