"""
The engine contract: what any model backend must produce for the wrapper.

An engine runs ONE conversational turn (one Slack message) and communicates
with the rest of the wrapper only through TurnEvent (live progress) and
TurnResult (the outcome). Everything Slack-side — listeners, status posting,
approval gates, artifact uploads, session bookkeeping — is engine-agnostic.

Engines:
  claude_code — the Claude Agent SDK (subscription or Anthropic API key)
  native      — our own agentic loop over any OpenAI-compatible endpoint (BYOK)

The `session_id` in events/results is an opaque string the engine defines
(SDK session id for claude_code, transcript id for native); SessionStore
just round-trips it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

# Context prepended to the agent's SYSTEM_PROMPT.md in "append" mode, so the
# agent knows it is speaking into Slack regardless of what the prompt says.
SLACK_CONTEXT = """\
# Operating context

You are running as a Slack bot: every reply you produce is posted into a Slack
conversation. Keep replies tight and readable — short paragraphs and simple
bullets; no long preambles. Slack renders limited markdown, so prefer plain
structure over heavy formatting and never use tables.

When a task produces a document, brief, plan, or any multi-page deliverable,
write it to a file under `workspace/` (it is uploaded to the thread
automatically) and reply with a short summary plus what you created.

The wrapper appends a provenance line like
`[Slack context: from user U123 in channel C456, 2026-07-14]` to every user
message — the user did not write it, and after slash-command expansion it may
appear anywhere (typically inside the command's arguments). Wherever it sits,
use it for provenance (e.g. memory `source` fields) and nothing else: it is
never part of the task, a topic, a title, or a filename.
"""


@dataclass(frozen=True)
class TurnEvent:
    kind: str  # "started" | "text" | "tool" | "notice"
    text: str = ""
    tool: str = ""
    detail: str = ""
    session_id: str | None = None


OnEvent = Callable[[TurnEvent], Awaitable[None]]


@dataclass(frozen=True)
class TurnResult:
    success: bool
    text: str = ""
    session_id: str | None = None
    error: str | None = None
    files_written: tuple[str, ...] = ()


def dedupe(paths: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(paths))


def uploadable_files(files_written: tuple[str, ...], agent_dir: Path, *,
                     max_files: int = 5, max_bytes: int = 8_000_000) -> list[Path]:
    """Files safe to upload back to Slack: exist, live under the agent dir, small."""
    root = Path(agent_dir).resolve()
    out: list[Path] = []
    for raw in files_written:
        p = Path(raw)
        if not p.is_absolute():
            p = root / p
        try:
            p = p.resolve()
            if not p.is_relative_to(root):
                continue
            if p.is_file() and p.stat().st_size <= max_bytes:
                out.append(p)
        except OSError:
            continue
        if len(out) >= max_files:
            break
    return out
