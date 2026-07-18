"""
Load the agent definition from the agent directory.

The agent directory is the whole personality of your bot:

    agent/
      SYSTEM_PROMPT.md            the agent's job, vibe, and rules
      agent.yaml                  which engine/model runs it (absent = Claude Code)
      .claude/commands/*.md       slash commands (invoked from Slack as !name)
      .claude/skills/*/SKILL.md   skills applied when the task matches
      .mcp.json                   MCP servers (both engines understand this)
      workspace/                  where the agent writes deliverables

With the claude-code engine, commands and skills are executed by Claude Code
itself (the SDK loads them because runs use cwd=agent_dir +
setting_sources=["project"]). With the native engine, the wrapper expands
commands and serves skills itself — which is why bodies/paths are loaded here.

agent.yaml declares WHICH model runs the agent but never contains secrets:
it names the env var that holds the key (api_key_env), so the agent dir stays
committable and shippable in images. Flat `key: value` pairs only — parsed by
the same minimal reader used for frontmatter, no YAML dependency.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

SYSTEM_PROMPT_FILE = "SYSTEM_PROMPT.md"
ENGINE_FILE = "agent.yaml"

ENGINES = ("claude-code", "native")


@dataclass(frozen=True)
class EngineConfig:
    """Which brain runs this agent. Defaults = today's behavior (Claude Code)."""

    engine: str = "claude-code"   # "claude-code" | "native"
    model: str = ""               # required for native (e.g. openai/gpt-5.2 on OpenRouter)
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str = "MODEL_API_KEY"        # env var NAME holding the key
    search_api_key_env: str = ""              # override; else TAVILY_API_KEY/BRAVE_API_KEY
    temperature: float | None = None
    # 0 = don't send a cap (safest across dialects: OpenAI's newest models
    # reject max_tokens, others ignore max_completion_tokens).
    max_tokens: int = 0
    # History kept per conversation (assistant/tool/user messages, not tokens).
    max_context_messages: int = 80

    def describe(self) -> str:
        if self.engine == "native":
            host = self.base_url.split("//")[-1].split("/")[0]
            return f"native · {self.model or 'MODEL UNSET'} @ {host}"
        return "claude-code"


@dataclass(frozen=True)
class CommandInfo:
    name: str  # invoked as /name (Claude Code) or !name (Slack)
    description: str = ""
    body: str = ""  # full text minus frontmatter; native engine expands $ARGUMENTS


@dataclass(frozen=True)
class SkillInfo:
    name: str
    description: str = ""
    path: str = ""  # SKILL.md location; native engine reads it on demand


@dataclass(frozen=True)
class AgentDefinition:
    system_prompt: str | None
    commands: tuple[CommandInfo, ...] = ()
    skills: tuple[SkillInfo, ...] = ()
    engine: EngineConfig = field(default_factory=EngineConfig)


def parse_frontmatter(text: str) -> dict[str, str]:
    """Minimal YAML-frontmatter reader: top-level `key: value` string pairs only."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return out
        if ":" in line and not line.startswith((" ", "\t")):
            key, _, val = line.partition(":")
            out[key.strip()] = val.strip().strip("'\"")
    return {}  # no closing fence ⇒ not frontmatter


def parse_flat_yaml(text: str) -> dict[str, str]:
    """`key: value` pairs, `#` comments and blank lines skipped. Same
    philosophy as parse_frontmatter: no YAML dependency for flat files."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" in stripped:
            key, _, val = stripped.partition(":")
            val = val.split(" #")[0].strip().strip("'\"")  # inline comments
            out[key.strip()] = val
    return out


def load_engine_config(agent_dir: Path) -> EngineConfig:
    """agent.yaml → EngineConfig. Absent/empty file = Claude Code, unchanged.

    Unknown engine values fall back to claude-code rather than erroring: a
    typo'd agent.yaml should degrade to the safe default, and app startup
    logs the resolved engine so the operator can see what happened.
    """
    path = Path(agent_dir) / ENGINE_FILE
    if not path.is_file():
        return EngineConfig()
    raw = parse_flat_yaml(path.read_text())

    def _f(name: str) -> float | None:
        try:
            return float(raw[name]) if raw.get(name) else None
        except ValueError:
            return None

    def _i(name: str, default: int) -> int:
        try:
            return int(raw[name]) if raw.get(name) else default
        except ValueError:
            return default

    engine = raw.get("engine", "claude-code").strip().lower()
    if engine not in ENGINES:
        engine = "claude-code"
    defaults = EngineConfig()
    return EngineConfig(
        engine=engine,
        model=raw.get("model", ""),
        base_url=(raw.get("base_url") or defaults.base_url).rstrip("/"),
        api_key_env=raw.get("api_key_env") or defaults.api_key_env,
        search_api_key_env=raw.get("search_api_key_env", ""),
        temperature=_f("temperature"),
        max_tokens=_i("max_tokens", defaults.max_tokens),
        max_context_messages=_i("max_context_messages", defaults.max_context_messages),
    )


def _strip_frontmatter(text: str) -> str:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return text
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "\n".join(lines[i + 1:])
    return text


def _first_sentence(text: str, limit: int = 140) -> str:
    for line in _strip_frontmatter(text).splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line if len(line) <= limit else line[: limit - 1] + "…"
    return ""


def load_agent(agent_dir: Path) -> AgentDefinition:
    agent_dir = Path(agent_dir)

    system_prompt: str | None = None
    prompt_path = agent_dir / SYSTEM_PROMPT_FILE
    if prompt_path.is_file():
        content = prompt_path.read_text().strip()
        system_prompt = content or None

    commands: list[CommandInfo] = []
    commands_dir = agent_dir / ".claude" / "commands"
    if commands_dir.is_dir():
        for path in sorted(commands_dir.glob("*.md")):
            text = path.read_text()
            meta = parse_frontmatter(text)
            commands.append(
                CommandInfo(
                    name=path.stem,
                    description=meta.get("description") or _first_sentence(text),
                    body=_strip_frontmatter(text).strip(),
                )
            )

    skills: list[SkillInfo] = []
    skills_dir = agent_dir / ".claude" / "skills"
    if skills_dir.is_dir():
        for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
            meta = parse_frontmatter(skill_md.read_text())
            skills.append(
                SkillInfo(
                    name=meta.get("name") or skill_md.parent.name,
                    description=meta.get("description", ""),
                    path=str(skill_md),
                )
            )

    return AgentDefinition(
        system_prompt=system_prompt,
        commands=tuple(commands),
        skills=tuple(skills),
        engine=load_engine_config(agent_dir),
    )
