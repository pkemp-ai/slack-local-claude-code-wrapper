"""Runtime configuration, loaded from environment / .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # read .env at import time; real env vars still win


def _clean(val: str | None) -> str | None:
    """Treat empty / placeholder values as unset."""
    if val is None:
        return None
    val = val.strip()
    if not val or val.endswith("...") or val in {"xoxb-...", "xapp-..."}:
        return None
    return val


def _bool(val: str | None, default: bool) -> bool:
    if val is None or not val.strip():
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _csv(val: str | None) -> tuple[str, ...]:
    return tuple(
        item.strip() for item in (val or "").replace(",", " ").split() if item.strip()
    )


@dataclass(frozen=True)
class Config:
    slack_bot_token: str | None
    slack_app_token: str | None
    agent_dir: Path
    sessions_file: Path
    agent_name: str = "claude-agent"
    auth_mode: str = "subscription"  # "subscription" | "api_key"
    oauth_token: str | None = None
    anthropic_api_key: str | None = None
    system_prompt_mode: str = "append"  # "append" | "replace"
    permission_mode: str = "bypassPermissions"
    model: str | None = None
    max_turns: int = 50
    max_concurrent: int = 2
    upload_artifacts: bool = True
    allowed_tools: tuple[str, ...] = ()
    disallowed_tools: tuple[str, ...] = ()
    # Slack user IDs allowed to talk to the agent. Empty = open (single-operator only).
    allowed_users: frozenset[str] = frozenset()
    # Extra env keys forwarded verbatim into each run (skill/command secrets).
    passthrough_env: tuple[str, ...] = ()
    # Tool-name patterns (fnmatch: `mcp__hubspot__*`, `Write`) that require an
    # in-Slack human approval before each call runs. Empty = no gating.
    gated_tools: tuple[str, ...] = ()
    # Slack user IDs whose Approve/Deny clicks count. Empty = fall back to
    # allowed_users (and if THAT is empty, anyone — warned at startup).
    approvers: frozenset[str] = frozenset()
    # Seconds a gate waits for a decision before auto-denying.
    approval_timeout: float = 3600.0
    # Native engine: where per-conversation transcripts live (its "sessions").
    transcripts_dir: Path = Path("./transcripts")

    @classmethod
    def from_env(cls, *, require_slack: bool = True) -> "Config":
        bot = _clean(os.getenv("SLACK_BOT_TOKEN"))
        app = _clean(os.getenv("SLACK_APP_TOKEN"))
        if require_slack:
            missing = [n for n, v in [("SLACK_BOT_TOKEN", bot), ("SLACK_APP_TOKEN", app)] if not v]
            if missing:
                raise RuntimeError(
                    f"Missing required env: {', '.join(missing)}. "
                    "Copy .env.example to .env and fill it in."
                )

        agent_dir = Path(os.getenv("AGENT_DIR", "./agent")).expanduser().resolve()
        sessions_file = Path(os.getenv("AGENT_SESSIONS_FILE", "./sessions.json")).expanduser()
        transcripts_dir = Path(
            os.getenv("AGENT_TRANSCRIPTS_DIR", str(sessions_file.parent / "transcripts"))
        ).expanduser()

        def _int(name: str, default: int) -> int:
            try:
                return int(os.getenv(name, str(default)))
            except ValueError:
                return default

        mode = os.getenv("AGENT_SYSTEM_PROMPT_MODE", "append").strip().lower()
        if mode not in {"append", "replace"}:
            mode = "append"

        return cls(
            slack_bot_token=bot,
            slack_app_token=app,
            agent_dir=agent_dir,
            sessions_file=sessions_file,
            agent_name=os.getenv("AGENT_NAME", "claude-agent").strip() or "claude-agent",
            auth_mode=os.getenv("AUTH_MODE", "subscription").strip().lower(),
            oauth_token=_clean(os.getenv("CLAUDE_CODE_OAUTH_TOKEN")),
            anthropic_api_key=_clean(os.getenv("ANTHROPIC_API_KEY")),
            system_prompt_mode=mode,
            permission_mode=os.getenv("AGENT_PERMISSION_MODE", "bypassPermissions").strip(),
            model=_clean(os.getenv("AGENT_MODEL")),
            max_turns=_int("AGENT_MAX_TURNS", 50),
            max_concurrent=max(1, _int("AGENT_MAX_CONCURRENT", 2)),
            upload_artifacts=_bool(os.getenv("AGENT_UPLOAD_ARTIFACTS"), True),
            allowed_tools=_csv(os.getenv("AGENT_ALLOWED_TOOLS")),
            disallowed_tools=_csv(os.getenv("AGENT_DISALLOWED_TOOLS")),
            allowed_users=frozenset(u.upper() for u in _csv(os.getenv("AGENT_ALLOWED_USERS"))),
            passthrough_env=_csv(os.getenv("AGENT_PASSTHROUGH_ENV")),
            gated_tools=_csv(os.getenv("AGENT_GATED_TOOLS")),
            approvers=frozenset(u.upper() for u in _csv(os.getenv("AGENT_APPROVERS"))),
            approval_timeout=float(max(30, _int("AGENT_APPROVAL_TIMEOUT", 3600))),
            transcripts_dir=transcripts_dir,
        )

    def is_authorized(self, user_id: str | None) -> bool:
        """Whether a Slack user may talk to the agent.

        Empty allowlist ⇒ open (fine for single-operator use, but the app LOGS a
        warning at startup). Set AGENT_ALLOWED_USERS before any shared use — the
        agent runs tools with permission_mode set in config (default bypasses
        permission prompts entirely).
        """
        if not self.allowed_users:
            return True
        return bool(user_id) and user_id.strip().upper() in self.allowed_users

    def can_approve(self, user_id: str | None) -> bool:
        """Whether a Slack user's Approve/Deny click on a gate counts.

        AGENT_APPROVERS is the intended narrow set (e.g. revops stakeholders,
        NOT everyone who may talk to the agent). When unset, falls back to
        is_authorized — startup warns about that.
        """
        if self.approvers:
            return bool(user_id) and user_id.strip().upper() in self.approvers
        return self.is_authorized(user_id)

    def agent_env(self) -> dict[str, str]:
        """
        The environment handed to each agent run's subprocess.

        Starts from the current process env, then enforces the auth mode so runs
        bill the way we intend:
          - subscription: ensure CLAUDE_CODE_OAUTH_TOKEN is present and
            ANTHROPIC_API_KEY is absent (it would otherwise take precedence and
            silently switch to metered billing).
          - api_key: ensure ANTHROPIC_API_KEY is present.
        """
        env = dict(os.environ)

        # The SDK merges this dict ON TOP of os.environ when spawning the CLI
        # ({**os.environ, **options.env}) — so deleting a key here does NOT
        # remove it from the subprocess. Removal must be an explicit
        # empty-string override, which the CLI treats as unset.
        def scrub(key: str) -> None:
            env[key] = ""

        # The agent subprocess never needs Slack credentials — don't let a
        # Bash-enabled agent (or a prompt-injected one) read them.
        scrub("SLACK_BOT_TOKEN")
        scrub("SLACK_APP_TOKEN")

        if self.auth_mode == "api_key":
            if self.anthropic_api_key:
                env["ANTHROPIC_API_KEY"] = self.anthropic_api_key
            else:
                scrub("ANTHROPIC_API_KEY")  # don't forward a placeholder
        else:  # subscription
            scrub("ANTHROPIC_API_KEY")
            if self.oauth_token:
                env["CLAUDE_CODE_OAUTH_TOKEN"] = self.oauth_token
            else:
                # No VALID token (e.g. the .env placeholder `sk-ant-oat01-...`, which
                # dotenv still loads into the environment). Scrub it so the SDK falls
                # back to the machine's `claude` login instead of trying to auth with
                # garbage — which returns 401 Invalid authentication credentials.
                scrub("CLAUDE_CODE_OAUTH_TOKEN")

        for key in self.passthrough_env:
            val = _clean(os.getenv(key))
            if val:
                env[key] = val

        return env

    def auth_summary(self) -> str:
        if self.auth_mode == "api_key":
            return (
                "api_key (ANTHROPIC_API_KEY, metered)"
                if self.anthropic_api_key
                else "api_key — but ANTHROPIC_API_KEY is UNSET"
            )
        return (
            "subscription (CLAUDE_CODE_OAUTH_TOKEN)"
            if self.oauth_token
            else "subscription — but CLAUDE_CODE_OAUTH_TOKEN is UNSET "
            "(will fall back to the machine's `claude` CLI login, which goes stale "
            "in a long-running bot)"
        )
