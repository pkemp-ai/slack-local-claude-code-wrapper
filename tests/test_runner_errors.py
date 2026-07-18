"""run_turn error-path behavior, with the real SDK message classes and a
monkeypatched query() — no subprocess, no network."""

from pathlib import Path

import claude_agent_sdk
from claude_agent_sdk import AssistantMessage, SystemMessage, TextBlock

from slackagent.config import Config
from slackagent.agent_dir import AgentDefinition
from slackagent.engines.claude_code import run_turn


def _cfg(tmp_path):
    return Config(
        slack_bot_token=None, slack_app_token=None,
        agent_dir=tmp_path, sessions_file=tmp_path / "s.json",
    )


async def _noop_event(ev):
    pass


async def test_midstream_crash_preserves_session_id(tmp_path, monkeypatch):
    """A post-init transport crash must keep the captured session id and text —
    otherwise the listener's stale-resume heuristic would wipe conversation
    memory and double-run the prompt."""

    def fake_query(*, prompt, options):
        async def gen():
            yield SystemMessage(subtype="init", data={"session_id": "s-live"})
            yield AssistantMessage(content=[TextBlock(text="partial work")], model="m")
            raise RuntimeError("transport died")
        return gen()

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    result = await run_turn(
        prompt="hi", config=_cfg(tmp_path), agent_def=AgentDefinition(system_prompt=None),
        on_event=_noop_event,
    )
    assert result.success is False
    assert "transport died" in (result.error or "")
    assert result.session_id == "s-live"   # NOT lost
    assert result.text == "partial work"


async def test_preinit_crash_has_no_session_id(tmp_path, monkeypatch):
    """Death before init is the stale-resume signature: session_id None."""

    def fake_query(*, prompt, options):
        async def gen():
            raise RuntimeError("boom at startup")
            yield  # pragma: no cover
        return gen()

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    result = await run_turn(
        prompt="hi", config=_cfg(tmp_path), agent_def=AgentDefinition(system_prompt=None),
        on_event=_noop_event, resume_session_id="s-old",
    )
    assert result.success is False
    assert result.session_id is None
