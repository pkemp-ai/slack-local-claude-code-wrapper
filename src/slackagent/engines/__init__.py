"""Engine dispatch: agent.yaml decides which backend runs a turn."""

from __future__ import annotations

from ..agent_dir import AgentDefinition
from ..config import Config
from ..gates import ToolGate
from .base import OnEvent, TurnEvent, TurnResult, uploadable_files  # re-export

__all__ = ["run_turn", "TurnEvent", "TurnResult", "OnEvent", "uploadable_files"]


async def run_turn(
    *,
    prompt: str,
    config: Config,
    agent_def: AgentDefinition,
    on_event: OnEvent,
    resume_session_id: str | None = None,
    tool_gate: ToolGate | None = None,
) -> TurnResult:
    """Route one turn to the engine the agent dir declares."""
    if agent_def.engine.engine == "native":
        from . import native

        return await native.run_turn(
            prompt=prompt, config=config, agent_def=agent_def, on_event=on_event,
            resume_session_id=resume_session_id, tool_gate=tool_gate,
        )
    from . import claude_code

    return await claude_code.run_turn(
        prompt=prompt, config=config, agent_def=agent_def, on_event=on_event,
        resume_session_id=resume_session_id, tool_gate=tool_gate,
    )
