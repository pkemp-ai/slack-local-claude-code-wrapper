"""
Built-in tools for the native engine.

Names deliberately mirror Claude Code's (Read, Write, Bash, WebSearch,
WebFetch) so one operator config — AGENT_GATED_TOOLS, AGENT_ALLOWED_TOOLS,
AGENT_DISALLOWED_TOOLS — means the same thing on either engine.

Safety posture matches the wrapper's conventions:
- Read is confined to the agent dir; Write additionally tracks files for the
  thread-upload flow. Escaping paths (.. or absolute outside) are refused.
- Bash runs with cwd=agent_dir and an env scrubbed of the wrapper's own
  secrets (Slack tokens via Config.agent_env, plus the model/search API keys,
  which the subprocess never needs). It is NOT a sandbox — same caveat as the
  Claude engine; gate it or disallow it in shared deployments.
- Every tool returns a STRING (the model-visible result); errors are returned
  as strings too, so the model can react instead of the turn dying.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from ..agent_dir import AgentDefinition
from ..config import Config

BASH_TIMEOUT_S = 120
OUTPUT_CAP = 16_000        # chars of tool output handed back to the model
FETCH_CAP = 8_000


@dataclass(frozen=True)
class NativeTool:
    name: str
    description: str
    parameters: dict  # JSON Schema for the arguments object
    run: Callable[[dict], Awaitable[str]]

    def spec(self) -> dict:
        """OpenAI-compatible tool declaration."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _cap(text: str, limit: int = OUTPUT_CAP) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated at {limit} chars]"


def _resolve_inside(agent_dir: Path, raw: str) -> Path | None:
    """Resolve a model-supplied path, refusing anything outside the agent dir."""
    p = Path(raw)
    if not p.is_absolute():
        p = agent_dir / p
    try:
        p = p.resolve()
        p.relative_to(agent_dir.resolve())
    except (ValueError, OSError):
        return None
    return p


def _bare_name(entry: str) -> str:
    """`Bash(ls:*)` → `Bash` — tool-list entries may carry Claude-style specifiers."""
    return entry.split("(", 1)[0].strip()


def filter_tools(tools: list[NativeTool], config: Config) -> list[NativeTool]:
    """Apply AGENT_ALLOWED_TOOLS / AGENT_DISALLOWED_TOOLS to the native set
    (built-ins AND MCP tools). Entries are fnmatch patterns on tool names, so
    `mcp__hubspot__*` works. Coarser than Claude Code: on this engine the
    lists control availability, and specifiers like `Bash(ls:*)` mean the
    whole tool.
    """
    import fnmatch

    def matches(name: str, entries: tuple[str, ...]) -> bool:
        return any(fnmatch.fnmatchcase(name, _bare_name(e)) for e in entries)

    tools = [t for t in tools if not matches(t.name, config.disallowed_tools)]
    if config.allowed_tools:
        tools = [t for t in tools if matches(t.name, config.allowed_tools)]
    return tools


def build_tools(
    config: Config,
    agent_def: AgentDefinition,
    files_written: list[str],
) -> list[NativeTool]:
    """The wrapper-built tool set (external systems come from MCP)."""
    agent_dir = config.agent_dir
    tools: list[NativeTool] = []

    # ── files ────────────────────────────────────────────────────────────────
    async def read_file(args: dict) -> str:
        path = _resolve_inside(agent_dir, str(args.get("file_path", "")))
        if path is None:
            return "error: path is outside the agent directory"
        if not path.is_file():
            return f"error: no such file: {args.get('file_path')}"
        try:
            return _cap(path.read_text(errors="replace"))
        except OSError as exc:
            return f"error: {exc}"

    tools.append(NativeTool(
        name="Read",
        description="Read a text file inside the agent directory "
                    "(workspace/, memory/, .claude/skills/…).",
        parameters={"type": "object",
                    "properties": {"file_path": {"type": "string",
                                                 "description": "Path relative to the agent directory"}},
                    "required": ["file_path"]},
        run=read_file,
    ))

    async def write_file(args: dict) -> str:
        raw = str(args.get("file_path", ""))
        path = _resolve_inside(agent_dir, raw)
        if path is None:
            return "error: path is outside the agent directory"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(args.get("content", "")))
        except OSError as exc:
            return f"error: {exc}"
        files_written.append(str(path))
        return f"wrote {path.relative_to(agent_dir.resolve())}"

    tools.append(NativeTool(
        name="Write",
        description="Write a text file inside the agent directory. Deliverables "
                    "belong under workspace/ (they upload to the Slack thread).",
        parameters={"type": "object",
                    "properties": {"file_path": {"type": "string"},
                                   "content": {"type": "string"}},
                    "required": ["file_path", "content"]},
        run=write_file,
    ))

    async def list_files(args: dict) -> str:
        path = _resolve_inside(agent_dir, str(args.get("path", ".")))
        if path is None or not path.is_dir():
            return "error: not a directory inside the agent dir"
        entries = sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name))
        lines = [f"{e.name}/" if e.is_dir() else e.name for e in entries[:200]]
        return "\n".join(lines) or "(empty)"

    tools.append(NativeTool(
        name="ListFiles",
        description="List a directory inside the agent directory.",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string", "description": "default: agent dir root"}}},
        run=list_files,
    ))

    # ── skills ───────────────────────────────────────────────────────────────
    if agent_def.skills:
        by_name = {s.name: s for s in agent_def.skills}

        async def read_skill(args: dict) -> str:
            skill = by_name.get(str(args.get("name", "")))
            if skill is None:
                return f"error: unknown skill; available: {', '.join(by_name)}"
            try:
                return _cap(Path(skill.path).read_text(errors="replace"))
            except OSError as exc:
                return f"error: {exc}"

        tools.append(NativeTool(
            name="ReadSkill",
            description="Load a skill's full instructions. Do this BEFORE work "
                        "the skill covers. Available: "
                        + "; ".join(f"{s.name} — {s.description}" for s in agent_def.skills),
            parameters={"type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"]},
            run=read_skill,
        ))

    # ── shell ────────────────────────────────────────────────────────────────
    async def bash(args: dict) -> str:
        command = str(args.get("command", "")).strip()
        if not command:
            return "error: empty command"
        env = config.agent_env()
        # The subprocess never needs the wrapper's own credentials — scrub the
        # native provider/search keys AND the Claude creds that agent_env()
        # injects (a native agent doesn't use them; an injected/malicious agent
        # could otherwise `echo $CLAUDE_CODE_OAUTH_TOKEN`).
        for key in (agent_def.engine.api_key_env, agent_def.engine.search_api_key_env,
                    "TAVILY_API_KEY", "BRAVE_API_KEY",
                    "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
            if key:
                env[key] = ""
        try:
            proc = await asyncio.create_subprocess_shell(
                command, cwd=str(agent_dir), env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=BASH_TIMEOUT_S)
            except asyncio.TimeoutError:
                proc.kill()
                return f"error: command timed out after {BASH_TIMEOUT_S}s"
        except OSError as exc:
            return f"error: {exc}"
        text = (out or b"").decode(errors="replace")
        status = "" if proc.returncode == 0 else f"\n[exit status {proc.returncode}]"
        return _cap(text) + status

    tools.append(NativeTool(
        name="Bash",
        description=f"Run a shell command (cwd = agent directory, {BASH_TIMEOUT_S}s timeout). "
                    "stdout+stderr are returned.",
        parameters={"type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"]},
        run=bash,
    ))

    # ── web ──────────────────────────────────────────────────────────────────
    search_key, search_provider = _search_credentials(config, agent_def)
    if search_key:
        async def web_search(args: dict) -> str:
            query = str(args.get("query", "")).strip()
            if not query:
                return "error: empty query"
            try:
                if search_provider == "brave":
                    return await _brave_search(search_key, query)
                return await _tavily_search(search_key, query)
            except Exception as exc:  # noqa: BLE001 — model-visible error
                return f"error: search failed: {exc}"

        tools.append(NativeTool(
            name="WebSearch",
            description=f"Search the web (via {search_provider}). Returns titles, "
                        "URLs, and snippets.",
            parameters={"type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"]},
            run=web_search,
        ))

    async def web_fetch(args: dict) -> str:
        url = str(args.get("url", "")).strip()
        if not url.startswith(("http://", "https://")):
            return "error: url must be http(s)"
        try:
            return await _fetch_text(url)
        except Exception as exc:  # noqa: BLE001
            return f"error: fetch failed: {exc}"

    tools.append(NativeTool(
        name="WebFetch",
        description="Fetch a URL and return its readable text (truncated).",
        parameters={"type": "object",
                    "properties": {"url": {"type": "string"}},
                    "required": ["url"]},
        run=web_fetch,
    ))

    return tools  # caller applies filter_tools() after adding MCP tools


# ── web helpers ──────────────────────────────────────────────────────────────

def _search_credentials(config: Config, agent_def: AgentDefinition) -> tuple[str | None, str]:
    """(api_key, provider) — explicit agent.yaml env var wins, else well-known ones."""
    import os

    explicit = agent_def.engine.search_api_key_env
    candidates = [explicit] if explicit else ["TAVILY_API_KEY", "BRAVE_API_KEY"]
    for env_name in candidates:
        val = (os.getenv(env_name) or "").strip()
        if val and not val.endswith("..."):
            provider = "brave" if "BRAVE" in env_name.upper() else "tavily"
            return val, provider
    return None, ""


async def _tavily_search(key: str, query: str) -> str:
    import aiohttp

    async with aiohttp.ClientSession() as http:
        async with http.post(
            "https://api.tavily.com/search",
            json={"api_key": key, "query": query, "max_results": 6},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            data = await resp.json()
    results = data.get("results") or []
    lines = [f"- {r.get('title', '?')}\n  {r.get('url', '')}\n  {r.get('content', '')[:300]}"
             for r in results]
    return _cap("\n".join(lines) or "(no results)")


async def _brave_search(key: str, query: str) -> str:
    import aiohttp

    async with aiohttp.ClientSession() as http:
        async with http.get(
            "https://api.search.brave.com/res/v1/web/search",
            params={"q": query, "count": 6},
            headers={"X-Subscription-Token": key, "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            data = await resp.json()
    results = (data.get("web") or {}).get("results") or []
    lines = [f"- {r.get('title', '?')}\n  {r.get('url', '')}\n  {r.get('description', '')[:300]}"
             for r in results]
    return _cap("\n".join(lines) or "(no results)")


_TAG_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
_HTML_RE = re.compile(r"<[^>]+>")


async def _fetch_text(url: str) -> str:
    import aiohttp

    async with aiohttp.ClientSession() as http:
        async with http.get(
            url, timeout=aiohttp.ClientTimeout(total=30),
            headers={"User-Agent": "slackagent/1.0 (+web_fetch tool)"},
        ) as resp:
            ctype = resp.headers.get("Content-Type", "")
            body = await resp.text(errors="replace")
    if "html" in ctype or body.lstrip()[:1] == "<":
        body = _TAG_RE.sub(" ", body)
        body = _HTML_RE.sub(" ", body)
        body = re.sub(r"\s+", " ", body)
    return _cap(body.strip(), FETCH_CAP)


def tool_result_content(value) -> str:
    """Normalize any tool return into the string the model sees."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str)
    except Exception:
        return str(value)
