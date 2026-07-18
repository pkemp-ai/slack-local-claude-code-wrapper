"""
MCP client for the native engine — external tools from agent/.mcp.json.

The file uses Claude Code's convention, so ONE agent directory carries its
integrations across both engines:

    {"mcpServers": {
        "hubspot": {"command": "npx", "args": ["-y", "@hubspot/mcp-server"],
                     "env": {"HUBSPOT_TOKEN": "${HUBSPOT_TOKEN}"}}}}

Tools surface as `mcp__<server>__<tool>` — the same names Claude Code gives
them — so AGENT_GATED_TOOLS patterns hit identically on either engine.

Lifecycle: connected per turn (an AsyncExitStack owns the subprocesses),
closed when the turn ends. A server that fails to start is skipped with a
notice rather than killing the turn — the agent still runs, minus that
integration. v1 supports stdio servers only; http/sse entries are skipped
with a notice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path

from .tools import NativeTool, _cap

log = logging.getLogger("slackagent")

MCP_FILE = ".mcp.json"
CALL_TIMEOUT_S = 120

_VAR_RE = re.compile(r"\$\{(\w+)\}")


def _expand(value: str, env: dict[str, str]) -> str:
    """${VAR} expansion, matching Claude Code's .mcp.json convention."""
    return _VAR_RE.sub(lambda m: env.get(m.group(1), ""), value)


def load_server_configs(agent_dir: Path) -> dict[str, dict]:
    path = Path(agent_dir) / MCP_FILE
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("%s unreadable (%s) — continuing without MCP", path, exc)
        return {}
    servers = raw.get("mcpServers")
    return servers if isinstance(servers, dict) else {}


class MCPManager:
    """Owns the per-turn MCP connections and exposes their tools."""

    def __init__(self, servers: dict[str, dict], base_env: dict[str, str]):
        self._servers = servers
        self._base_env = base_env
        self._stack: AsyncExitStack | None = None

    async def connect(self) -> tuple[list[NativeTool], list[str]]:
        """Start every configured server. Returns (tools, notices)."""
        tools: list[NativeTool] = []
        notices: list[str] = []
        if not self._servers:
            return tools, notices

        try:
            from mcp import ClientSession, StdioServerParameters  # type: ignore
            from mcp.client.stdio import stdio_client  # type: ignore
        except Exception as exc:  # pragma: no cover - import guard
            return tools, [f"mcp package unavailable ({exc}) — external tools skipped"]

        self._stack = AsyncExitStack()
        for name, spec in self._servers.items():
            if not isinstance(spec, dict):
                continue
            kind = (spec.get("type") or "stdio").lower()
            if kind != "stdio":
                notices.append(f"MCP server '{name}': type '{kind}' not supported yet — skipped")
                continue
            command = spec.get("command")
            if not command:
                notices.append(f"MCP server '{name}': no command — skipped")
                continue
            server_env = dict(self._base_env)
            for k, v in (spec.get("env") or {}).items():
                server_env[k] = _expand(str(v), dict(os.environ))
            try:
                params = StdioServerParameters(
                    command=command,
                    args=[_expand(str(a), dict(os.environ)) for a in (spec.get("args") or [])],
                    env=server_env,
                )
                read, write = await self._stack.enter_async_context(stdio_client(params))
                session = await self._stack.enter_async_context(ClientSession(read, write))
                await asyncio.wait_for(session.initialize(), timeout=30)
                listing = await asyncio.wait_for(session.list_tools(), timeout=30)
            except Exception as exc:  # noqa: BLE001 — a bad server must not kill the turn
                notices.append(f"MCP server '{name}' failed to start: {exc}")
                log.warning("MCP server %s failed", name, exc_info=True)
                continue
            for t in listing.tools:
                tools.append(self._wrap(session, name, t))
        return tools, notices

    def _wrap(self, session, server: str, t) -> NativeTool:
        tool_name = f"mcp__{server}__{t.name}"

        async def run(args: dict, _session=session, _name=t.name) -> str:
            try:
                result = await asyncio.wait_for(
                    _session.call_tool(_name, args or {}), timeout=CALL_TIMEOUT_S
                )
            except asyncio.TimeoutError:
                return f"error: MCP call timed out after {CALL_TIMEOUT_S}s"
            except Exception as exc:  # noqa: BLE001 — model-visible error
                return f"error: MCP call failed: {exc}"
            parts = []
            for item in getattr(result, "content", []) or []:
                text = getattr(item, "text", None)
                parts.append(text if text is not None else str(item))
            body = _cap("\n".join(parts) or "(no content)")
            if getattr(result, "isError", False):
                return f"error: {body}"
            return body

        schema = getattr(t, "inputSchema", None) or {"type": "object", "properties": {}}
        return NativeTool(
            name=tool_name,
            description=(t.description or f"{t.name} on MCP server {server}")[:1000],
            parameters=schema,
            run=run,
        )

    async def aclose(self) -> None:
        if self._stack is not None:
            try:
                await self._stack.aclose()
            except Exception:
                log.debug("MCP shutdown error", exc_info=True)
            self._stack = None
