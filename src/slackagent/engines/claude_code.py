"""
Claude Code engine — executes one turn via the Claude Agent SDK.

⚠️  This is the ONLY module coupled to the claude-agent-sdk surface. The SDK's
message/option classes can shift between versions, so all version-sensitive code
lives here. If the first boot surfaces an import/attribute error, this file is
where you adjust — everything upstream depends only on TurnResult/TurnEvent.

Auth: the SDK reads CLAUDE_CODE_OAUTH_TOKEN from the run environment and bills
against the Claude subscription. We hand the env to each call via
ClaudeAgentOptions(env=...) (see Config.agent_env) rather than the parent process
env, because the bot may run detached from the shell that defined those vars —
and a per-call env keeps concurrent runs isolated.

Approval gates: when the caller supplies `tool_gate` and config names gated
tools, we install a PreToolUse hook (gates.make_gate_hook). Hooks fire before
the permission system on EVERY tool call — including under bypassPermissions,
which is why gating works despite the wrapper's default permission mode. The
matcher timeout must outlive the human decision window, so it is set from
config.approval_timeout plus slack; the SDK default (60s) would kill a gate
long before a stakeholder sees it.
"""

from __future__ import annotations

from ..agent_dir import AgentDefinition
from ..config import Config
from ..gates import ToolGate, make_gate_hook
from .base import SLACK_CONTEXT, OnEvent, TurnEvent, TurnResult, dedupe

# Tools whose input names a file the agent is writing — used to surface
# deliverables back into the Slack thread.
_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def build_system_prompt(config: Config, agent_system_prompt: str | None):
    """The SDK `system_prompt` option value for this agent.

    append (default): keep the Claude Code preset (tool competence, environment
    awareness) and append the Slack context + the agent's SYSTEM_PROMPT.md.
    replace: use SYSTEM_PROMPT.md verbatim as the entire system prompt.
    """
    if config.system_prompt_mode == "replace" and agent_system_prompt:
        return agent_system_prompt
    parts = [SLACK_CONTEXT]
    if agent_system_prompt:
        parts.append(agent_system_prompt)
    return {"type": "preset", "preset": "claude_code", "append": "\n\n".join(parts)}


async def run_turn(
    *,
    prompt: str,
    config: Config,
    agent_def: AgentDefinition,
    on_event: OnEvent,
    resume_session_id: str | None = None,
    tool_gate: ToolGate | None = None,
) -> TurnResult:
    """Run one turn (one Slack message) against the agent directory."""
    try:
        from claude_agent_sdk import (  # type: ignore
            AssistantMessage,
            ClaudeAgentOptions,
            HookMatcher,
            ResultMessage,
            SystemMessage,
            TextBlock,
            ToolUseBlock,
            query,
        )
    except Exception as exc:  # pragma: no cover - import guard
        return TurnResult(
            success=False,
            error=f"claude-agent-sdk import failed: {exc!r}. Is it installed in the venv?",
        )

    # Initialized before the try so the exception path below can still report
    # whatever was captured before the crash — the session id in particular:
    # losing it would make a mid-stream transport error indistinguishable from
    # a stale-resume failure upstream.
    session_id: str | None = None
    final_text = ""
    assistant_error: str | None = None  # last per-message error, if any
    pending: TurnResult | None = None   # captured at ResultMessage
    files_written: list[str] = []

    try:
        opts_kwargs: dict = {
            "cwd": str(config.agent_dir),
            "permission_mode": config.permission_mode,
            "env": config.agent_env(),  # per-call env: auth isolated per run
            # Load the agent dir's .claude/ (commands, skills, settings, CLAUDE.md).
            "setting_sources": ["project"],
            "system_prompt": build_system_prompt(config, agent_def.system_prompt),
            "max_turns": config.max_turns,
        }
        if resume_session_id:
            opts_kwargs["resume"] = resume_session_id
        if config.model:
            opts_kwargs["model"] = config.model
        if config.allowed_tools:
            opts_kwargs["allowed_tools"] = list(config.allowed_tools)
        if config.disallowed_tools:
            opts_kwargs["disallowed_tools"] = list(config.disallowed_tools)
        if tool_gate is not None and config.gated_tools:
            # matcher=None → the hook sees every tool call and does its own
            # (fnmatch) matching in-process; non-gated tools return "no
            # opinion" in microseconds. Converting our fnmatch patterns to the
            # CLI's regex matcher would save that round-trip but risk silently
            # ungating a tool on any translation mismatch.
            opts_kwargs["hooks"] = {
                "PreToolUse": [
                    HookMatcher(
                        matcher=None,
                        hooks=[make_gate_hook(config.gated_tools, tool_gate)],
                        timeout=config.approval_timeout + 60,
                    )
                ]
            }
        options = ClaudeAgentOptions(**opts_kwargs)

        # Drain the generator to completion rather than returning early — an
        # early return leaves query()'s async generator un-closed and triggers
        # "aclose(): asynchronous generator is already running" at GC, leaking
        # the SDK subprocess/anyio state over a long-lived bot.
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, SystemMessage):
                data = getattr(message, "data", {}) or {}
                if getattr(message, "subtype", None) == "init":
                    session_id = data.get("session_id")
                    await on_event(TurnEvent("started", session_id=session_id))

            elif isinstance(message, AssistantMessage):
                err = getattr(message, "error", None)
                if err:
                    assistant_error = str(err)
                    await on_event(TurnEvent("notice", text=f"assistant error: {assistant_error}"))
                for block in getattr(message, "content", []) or []:
                    if isinstance(block, TextBlock):
                        text = (block.text or "").strip()
                        if text:
                            final_text = text
                            await on_event(TurnEvent("text", text=text))
                    elif isinstance(block, ToolUseBlock):
                        if block.name in _WRITE_TOOLS:
                            inp = getattr(block, "input", None) or {}
                            path = inp.get("file_path") or inp.get("notebook_path")
                            if path:
                                files_written.append(str(path))
                        await on_event(
                            TurnEvent("tool", tool=block.name, detail=_tool_detail(block))
                        )

            elif isinstance(message, ResultMessage) and pending is None:
                subtype = getattr(message, "subtype", "")
                is_error = bool(getattr(message, "is_error", False))
                api_status = getattr(message, "api_error_status", None)
                result_text = getattr(message, "result", None) or final_text
                # A run can report subtype=="success" yet is_error=True (e.g. an
                # API/HTTP error like 429/529) — treat that as a failure.
                if subtype == "success" and not is_error:
                    pending = TurnResult(
                        success=True,
                        text=result_text or "",
                        session_id=session_id,
                        files_written=dedupe(files_written),
                    )
                else:
                    reason = subtype or "unknown error"
                    if is_error and api_status:
                        reason = f"{reason} (api_status={api_status})"
                    if assistant_error:
                        reason = f"{reason}; {assistant_error}"
                    pending = TurnResult(
                        success=False,
                        text=result_text or "",
                        session_id=session_id,
                        error=f"agent ended with: {reason}",
                        files_written=dedupe(files_written),
                    )

        if pending is not None:
            return pending

        # Iterator ended without an explicit ResultMessage.
        if assistant_error:
            return TurnResult(
                success=False, text=final_text, session_id=session_id,
                error=f"agent ended without result; {assistant_error}",
                files_written=dedupe(files_written),
            )
        return TurnResult(
            success=True, text=final_text, session_id=session_id,
            files_written=dedupe(files_written),
        )

    except Exception as exc:
        return TurnResult(
            success=False,
            error=f"{type(exc).__name__}: {exc}",
            session_id=session_id,
            text=final_text,
            files_written=dedupe(files_written),
        )


def _tool_detail(block) -> str:
    """A short, human-readable hint of what a tool call is doing."""
    inp = getattr(block, "input", None) or {}
    for key in ("command", "file_path", "notebook_path", "path", "pattern", "query", "url", "prompt", "description"):
        if isinstance(inp, dict) and inp.get(key):
            val = str(inp[key])
            return val if len(val) <= 120 else val[:117] + "..."
    return ""
