"""
Native engine — a self-owned agentic loop over any OpenAI-compatible endpoint.

This is the BYOK path: agent.yaml names a model, a base_url, and the env var
holding the key. One dialect covers OpenAI, OpenRouter (any model in their
catalog), Groq, Together, Mistral, DeepSeek, local Ollama/vLLM, and the
OpenAI-compat layers of Anthropic and Gemini.

What Claude Code gave us for free, this module does explicitly:
  loop        — chat completion → tool_calls → execute → repeat, ≤ max_turns
  tools       — tools.build_tools (Read/Write/Bash/Web*, Claude-compatible
                names) + MCP servers from .mcp.json (mcp__server__tool)
  commands    — /name is expanded here from .claude/commands/*.md ($ARGUMENTS)
  skills      — indexed in the system prompt; loaded on demand via ReadSkill
  sessions    — a JSON transcript per conversation under transcripts_dir;
                the transcript id is this engine's opaque session_id
  gates       — enforced IN the dispatch: a gated tool call waits on tool_gate
                and a denial becomes a model-visible tool error (fail closed
                if the approval flow itself breaks) — same semantics as the
                claude_code engine's PreToolUse hook

Failure shape matters upstream: any error after the "started" event returns
success=False WITH session_id set, so the listener's stale-resume retry (which
keys on session_id=None) never double-runs a native turn.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path

from ..agent_dir import AgentDefinition, CommandInfo
from ..config import Config
from ..gates import Decision, ToolGate, tool_is_gated
from .base import SLACK_CONTEXT, OnEvent, TurnEvent, TurnResult, dedupe
from .mcp_servers import MCPManager, load_server_configs
from .tools import NativeTool, build_tools, filter_tools, tool_result_content

log = logging.getLogger("slackagent")

REQUEST_TIMEOUT_S = 600


# ── prompt assembly ──────────────────────────────────────────────────────────

def expand_command(prompt: str, commands: tuple[CommandInfo, ...]) -> str:
    """`/name args` → the command file's body with $ARGUMENTS substituted.

    Claude Code does this inside the CLI; here the wrapper owns it. Unknown
    commands pass through untouched (the model sees the literal text). The
    args include whatever the listener appended (provenance trailer) — same
    behavior as Claude Code, and SLACK_CONTEXT explains it to the model.
    """
    if not prompt.startswith("/"):
        return prompt
    parts = prompt[1:].split(None, 1)
    if not parts:
        return prompt
    name, args = parts[0], (parts[1] if len(parts) > 1 else "")
    cmd = next((c for c in commands if c.name == name), None)
    if cmd is None or not cmd.body:
        return prompt
    if "$ARGUMENTS" in cmd.body:
        return cmd.body.replace("$ARGUMENTS", args)
    return f"{cmd.body}\n\n{args}".strip()


def build_system_prompt(config: Config, agent_def: AgentDefinition) -> str:
    if config.system_prompt_mode == "replace" and agent_def.system_prompt:
        base = agent_def.system_prompt
    else:
        parts = [SLACK_CONTEXT]
        if agent_def.system_prompt:
            parts.append(agent_def.system_prompt)
        base = "\n\n".join(parts)
    if agent_def.skills:
        lines = "\n".join(f"- {s.name}: {s.description}" for s in agent_def.skills)
        base += (
            "\n\n# Skills\n"
            "Specialized instructions you MUST load (ReadSkill tool) before "
            "doing work they cover:\n" + lines
        )
    return base


# ── transcripts (this engine's sessions) ─────────────────────────────────────

def _transcript_path(config: Config, session_id: str) -> Path:
    return config.transcripts_dir / f"{session_id}.json"


def load_transcript(config: Config, session_id: str) -> list[dict]:
    try:
        raw = json.loads(_transcript_path(config, session_id).read_text())
        msgs = raw.get("messages")
        if isinstance(msgs, list):
            return [m for m in msgs if isinstance(m, dict) and m.get("role")]
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return []  # missing/corrupt transcript = fresh start, same id


def save_transcript(config: Config, session_id: str, messages: list[dict], model: str) -> None:
    """Best-effort: a full disk must not eat an already-paid-for turn."""
    try:
        config.transcripts_dir.mkdir(parents=True, exist_ok=True)
        _transcript_path(config, session_id).write_text(
            json.dumps({"messages": messages, "model": model, "updated": int(time.time())})
        )
    except OSError:
        log.warning("could not persist transcript %s", session_id, exc_info=True)


def trim_history(history: list[dict], max_messages: int) -> list[dict]:
    """Keep the most recent messages, cutting only at a user-turn boundary so
    an assistant tool_calls message is never separated from its tool results
    (providers reject such transcripts)."""
    if len(history) <= max_messages:
        return history
    trimmed = history[-max_messages:]
    while trimmed and trimmed[0].get("role") != "user":
        trimmed.pop(0)
    return trimmed


# ── the loop ─────────────────────────────────────────────────────────────────

def _detail(args: dict) -> str:
    for key in ("command", "file_path", "path", "pattern", "query", "url", "name"):
        if args.get(key):
            val = str(args[key])
            return val if len(val) <= 120 else val[:117] + "..."
    text = json.dumps(args, default=str)
    return text if len(text) <= 120 else text[:117] + "..."


async def _dispatch(
    name: str,
    args: dict,
    by_name: dict[str, NativeTool],
    config: Config,
    tool_gate: ToolGate | None,
) -> str:
    tool = by_name.get(name)
    if tool is None:
        return f"error: unknown tool '{name}'; available: {', '.join(sorted(by_name))}"
    if tool_gate is not None and tool_is_gated(name, config.gated_tools):
        try:
            decision = await tool_gate(name, args)
        except Exception as exc:  # noqa: BLE001 — fail closed, like the hook path
            decision = Decision(
                approved=False,
                reason=f"approval flow failed ({type(exc).__name__}: {exc}); denying to be safe",
            )
        if not decision.approved:
            reason = decision.reason or "denied by a human in Slack"
            return f"PERMISSION DENIED: {reason}"
    try:
        return tool_result_content(await tool.run(args))
    except Exception as exc:  # noqa: BLE001 — model-visible error, turn survives
        log.warning("tool %s crashed", name, exc_info=True)
        return f"error: tool {name} crashed: {type(exc).__name__}: {exc}"


async def run_turn(
    *,
    prompt: str,
    config: Config,
    agent_def: AgentDefinition,
    on_event: OnEvent,
    resume_session_id: str | None = None,
    tool_gate: ToolGate | None = None,
    client=None,  # injectable for tests; prod builds AsyncOpenAI below
) -> TurnResult:
    eng = agent_def.engine
    # Config errors return session_id=resume_session_id (not None): a None id is
    # the listener's stale-resume signal, and retrying a misconfigured agent
    # "fresh" just fails identically with a misleading "session unavailable".
    if not eng.model:
        return TurnResult(success=False, session_id=resume_session_id, error=(
            "agent.yaml sets engine: native but no model. "
            "Add e.g.  model: openai/gpt-5.2  (whatever your endpoint names it)."
        ))
    owns_client = client is None
    if client is None:
        api_key = (os.getenv(eng.api_key_env) or "").strip()
        if not api_key or api_key.endswith("..."):
            return TurnResult(success=False, session_id=resume_session_id, error=(
                f"no API key: agent.yaml expects it in ${eng.api_key_env}, "
                "which is unset (or a placeholder) in the environment/.env."
            ))
        try:
            from openai import AsyncOpenAI  # type: ignore
        except Exception as exc:  # pragma: no cover - import guard
            return TurnResult(success=False, session_id=resume_session_id, error=(
                f"openai package import failed: {exc!r}. Is it installed in the venv?"
            ))
        client = AsyncOpenAI(
            api_key=api_key, base_url=eng.base_url,
            timeout=REQUEST_TIMEOUT_S, max_retries=2,
        )

    session_id = resume_session_id or uuid.uuid4().hex[:16]
    history = trim_history(
        load_transcript(config, session_id) if resume_session_id else [],
        eng.max_context_messages,
    )
    await on_event(TurnEvent("started", session_id=session_id))

    files_written: list[str] = []
    tools = build_tools(config, agent_def, files_written)
    mcp = MCPManager(load_server_configs(config.agent_dir), base_env=config.agent_env())
    final_text = ""
    try:
        mcp_tools, notices = await mcp.connect()
        for notice in notices:
            await on_event(TurnEvent("notice", text=notice))
        tools = filter_tools(tools + mcp_tools, config)
        by_name = {t.name: t for t in tools}

        messages: list[dict] = [
            {"role": "system", "content": build_system_prompt(config, agent_def)},
            *history,
            {"role": "user", "content": expand_command(prompt, agent_def.commands)},
        ]

        request_kwargs: dict = {"model": eng.model}
        if tools:
            request_kwargs["tools"] = [t.spec() for t in tools]
        if eng.temperature is not None:
            request_kwargs["temperature"] = eng.temperature
        if eng.max_tokens:
            request_kwargs["max_tokens"] = eng.max_tokens

        for _ in range(max(1, config.max_turns)):
            resp = await client.chat.completions.create(messages=messages, **request_kwargs)
            msg = resp.choices[0].message
            text = (msg.content or "").strip()
            if text:
                final_text = text
                await on_event(TurnEvent("text", text=text))

            tool_calls = list(msg.tool_calls or [])
            if not tool_calls:
                messages.append({"role": "assistant", "content": msg.content or ""})
                save_transcript(config, session_id, messages[1:], eng.model)
                return TurnResult(
                    success=True, text=final_text, session_id=session_id,
                    files_written=dedupe(files_written),
                )

            messages.append({
                "role": "assistant",
                "content": msg.content or None,
                "tool_calls": [
                    {"id": tc.id, "type": "function",
                     "function": {"name": tc.function.name,
                                  "arguments": tc.function.arguments or "{}"}}
                    for tc in tool_calls
                ],
            })
            for tc in tool_calls:
                name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                    if not isinstance(args, dict):
                        args = {}
                except json.JSONDecodeError:
                    args = {}
                await on_event(TurnEvent("tool", tool=name, detail=_detail(args)))
                result = await _dispatch(name, args, by_name, config, tool_gate)
                messages.append({
                    "role": "tool", "tool_call_id": tc.id, "content": result,
                })

        # Loop budget exhausted mid-task — persist progress so a follow-up
        # message can pick the conversation back up.
        save_transcript(config, session_id, messages[1:], eng.model)
        return TurnResult(
            success=False, text=final_text, session_id=session_id,
            error=f"agent ended with: max turns ({config.max_turns}) reached",
            files_written=dedupe(files_written),
        )

    except Exception as exc:  # noqa: BLE001 — one failure shape upstream
        return TurnResult(
            success=False,
            error=f"{type(exc).__name__}: {exc}",
            session_id=session_id,
            text=final_text,
            files_written=dedupe(files_written),
        )
    finally:
        await mcp.aclose()
        # Close the per-turn client we built (wraps an httpx pool); leaving it
        # to GC leaks sockets/FDs over a long-lived bot. An injected client
        # (tests) is the caller's to manage.
        if owns_client:
            try:
                await client.close()
            except Exception:
                log.debug("client close failed", exc_info=True)
