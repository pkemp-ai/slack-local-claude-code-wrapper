"""
Smoke-test the agent WITHOUT Slack: run one turn from the terminal.

    uv run slackagent-smoke 'hello — who are you and what can you do?'
    uv run slackagent-smoke '!brief eco-friendly water bottles'

(Single quotes: `!` inside double quotes triggers shell history expansion.)

Uses the same config, agent directory, and runner as the bot, so if this works,
the only thing left to verify is the Slack connection. Slack tokens are NOT
required. `!name` is translated to the /name command exactly like in Slack.
"""

from __future__ import annotations

import asyncio
import sys
import time

from .agent_dir import load_agent
from .config import Config
from .engines import TurnEvent, run_turn
from .slack.listeners import engine_status, parse_input


async def _smoke(prompt_text: str) -> int:
    config = Config.from_env(require_slack=False)
    if not config.agent_dir.is_dir():
        print(f"agent dir not found: {config.agent_dir}", file=sys.stderr)
        return 2
    agent_def = load_agent(config.agent_dir)

    parsed = parse_input(prompt_text)
    if parsed.kind != "prompt":
        print("give me a prompt or a !command to run", file=sys.stderr)
        return 2

    print(f"agent dir : {config.agent_dir}")
    print(f"engine    : {engine_status(agent_def, config)}")
    print(f"prompt    : {parsed.prompt}")
    if config.gated_tools:
        print(f"NOTE      : AGENT_GATED_TOOLS ({', '.join(config.gated_tools)}) "
              "is NOT enforced in smoke mode — approvals need Slack.")
    print("-" * 60)

    async def on_event(ev: TurnEvent) -> None:
        if ev.kind == "started":
            print(f"[session {ev.session_id}]")
        elif ev.kind == "tool":
            print(f"[tool] {ev.tool}: {ev.detail}")
        elif ev.kind == "notice":
            print(f"[notice] {ev.text}")

    # Same provenance trailer shape the Slack listener appends, honestly
    # attributed — so memory `source` fields never get invented in smoke runs.
    prompt = (
        f"{parsed.prompt}\n\n"
        f"[Slack context: from the operator via smoke test, {time.strftime('%Y-%m-%d')}]"
    )
    result = await run_turn(
        prompt=prompt,
        config=config,
        agent_def=agent_def,
        on_event=on_event,
    )

    print("-" * 60)
    if result.success:
        print(result.text or "(no text)")
        if result.files_written:
            print(f"\nfiles written: {', '.join(result.files_written)}")
        return 0
    print(f"FAILED: {result.error}", file=sys.stderr)
    if result.text:
        print(result.text, file=sys.stderr)
    return 1


def main() -> None:
    if len(sys.argv) < 2:
        print('usage: slackagent-smoke "<prompt or !command>"', file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(asyncio.run(_smoke(" ".join(sys.argv[1:]))))


if __name__ == "__main__":
    main()
