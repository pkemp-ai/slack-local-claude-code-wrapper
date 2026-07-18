"""
Entry point: build the Bolt AsyncApp, load the agent definition, wire listeners,
and connect over Socket Mode (no public URL needed).
"""

from __future__ import annotations

import asyncio
import logging

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.app.async_app import AsyncApp

from .agent_dir import SYSTEM_PROMPT_FILE, load_agent
from .config import Config
from .sessions import SessionStore
from .slack import listeners

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("slackagent")


async def run() -> None:
    config = Config.from_env()

    if not config.agent_dir.is_dir():
        raise RuntimeError(
            f"Agent directory not found: {config.agent_dir}. "
            "Set AGENT_DIR in .env or run from the repo root (default ./agent)."
        )

    agent_def = load_agent(config.agent_dir)
    log.info("agent dir: %s", config.agent_dir)
    log.info(
        "loaded agent: system prompt %s · %d command(s) · %d skill(s)",
        "present" if agent_def.system_prompt else "MISSING",
        len(agent_def.commands),
        len(agent_def.skills),
    )
    if not agent_def.system_prompt:
        log.warning(
            "%s/%s is missing or empty — the agent runs with no custom persona. "
            "Write one to give it a job, vibe, and rules.",
            config.agent_dir, SYSTEM_PROMPT_FILE,
        )
    log.info("engine: %s", listeners.engine_status(agent_def, config))
    if agent_def.engine.engine == "native" and not agent_def.engine.model:
        log.warning("agent.yaml sets engine: native but no model — every turn will fail")
    if not config.allowed_users:
        log.warning(
            "AGENT_ALLOWED_USERS is empty — ANY user who can see the bot can drive it "
            "(runs execute with permission_mode=%s). Set an allowlist before shared use.",
            config.permission_mode,
        )
    else:
        log.info("authorized users: %d configured", len(config.allowed_users))

    if config.gated_tools:
        log.info(
            "approval gates: tools matching [%s] require in-Slack approval "
            "(timeout %ds → deny)",
            ", ".join(config.gated_tools), int(config.approval_timeout),
        )
        if config.approvers:
            log.info("approvers: %d configured", len(config.approvers))
        elif config.allowed_users:
            log.warning(
                "AGENT_APPROVERS is empty — falling back to AGENT_ALLOWED_USERS, "
                "so anyone who can drive the agent can also approve its gated "
                "actions. Set AGENT_APPROVERS to keep those roles separate."
            )
        else:
            log.warning(
                "AGENT_APPROVERS and AGENT_ALLOWED_USERS are both empty — ANY "
                "user can approve gated actions, which defeats the gate. Set "
                "AGENT_APPROVERS before shared use."
            )

    store = SessionStore(config.sessions_file)
    store.load()
    if len(store):
        log.info("resumed %d saved conversation session(s)", len(store))

    app = AsyncApp(token=config.slack_bot_token)

    auth = await app.client.auth_test()
    bot_user_id = auth.get("user_id")
    log.info("connected as %s (bot user %s)", auth.get("user"), bot_user_id)

    deps = listeners.Deps(
        config=config, agent_def=agent_def, store=store, bot_user_id=bot_user_id
    )
    listeners.register(app, deps)

    handler = AsyncSocketModeHandler(app, config.slack_app_token)
    log.info("starting Socket Mode — say hi to your agent in Slack")
    await handler.start_async()


def main() -> None:
    """Console-script entry (see [project.scripts] in pyproject)."""
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        log.info("shutting down")


if __name__ == "__main__":
    main()
