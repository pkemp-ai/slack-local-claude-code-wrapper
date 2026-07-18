import os

import pytest

from slackagent.config import Config, _clean


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith(("SLACK_", "AGENT_", "CLAUDE_", "ANTHROPIC_", "AUTH_")):
            monkeypatch.delenv(key, raising=False)


def test_clean_rejects_placeholders():
    assert _clean("xoxb-...") is None
    assert _clean("sk-ant-oat01-...") is None
    assert _clean("") is None
    assert _clean("  ") is None
    assert _clean(None) is None
    assert _clean(" xoxb-real ") == "xoxb-real"


def test_missing_slack_tokens_raises(monkeypatch):
    with pytest.raises(RuntimeError, match="SLACK_BOT_TOKEN"):
        Config.from_env()


def test_smoke_mode_skips_slack_requirement():
    cfg = Config.from_env(require_slack=False)
    assert cfg.slack_bot_token is None


def test_defaults(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-1")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-1")
    cfg = Config.from_env()
    assert cfg.system_prompt_mode == "append"
    assert cfg.permission_mode == "bypassPermissions"
    assert cfg.max_turns == 50
    assert cfg.max_concurrent == 2
    assert cfg.upload_artifacts is True
    assert cfg.allowed_users == frozenset()
    assert cfg.agent_dir.name == "agent"


def test_invalid_prompt_mode_falls_back(monkeypatch):
    monkeypatch.setenv("AGENT_SYSTEM_PROMPT_MODE", "yolo")
    cfg = Config.from_env(require_slack=False)
    assert cfg.system_prompt_mode == "append"


def test_allowed_users_parsing(monkeypatch):
    monkeypatch.setenv("AGENT_ALLOWED_USERS", "u111, U222  U333")
    cfg = Config.from_env(require_slack=False)
    assert cfg.allowed_users == {"U111", "U222", "U333"}
    assert cfg.is_authorized("u222")
    assert cfg.is_authorized("U111")
    assert not cfg.is_authorized("U999")
    assert not cfg.is_authorized(None)


def test_empty_allowlist_is_open():
    cfg = Config.from_env(require_slack=False)
    assert cfg.is_authorized("UANYONE")


def test_tool_lists(monkeypatch):
    monkeypatch.setenv("AGENT_DISALLOWED_TOOLS", "Bash, WebSearch")
    cfg = Config.from_env(require_slack=False)
    assert cfg.disallowed_tools == ("Bash", "WebSearch")


# NOTE on the `== ""` assertions: the SDK spawns the CLI with
# {**os.environ, **options.env} — a key ABSENT from our dict is silently
# re-inherited from os.environ. Removal therefore must be an explicit
# empty-string override.

def test_agent_env_never_leaks_slack_tokens(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-real")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-real")
    cfg = Config.from_env()
    env = cfg.agent_env()
    assert env["SLACK_BOT_TOKEN"] == ""
    assert env["SLACK_APP_TOKEN"] == ""


def test_agent_env_subscription_overrides_api_key_to_empty(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-real")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-real")
    cfg = Config.from_env(require_slack=False)
    env = cfg.agent_env()
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-real"


def test_agent_env_subscription_overrides_placeholder_token_to_empty(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-...")
    cfg = Config.from_env(require_slack=False)
    env = cfg.agent_env()
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""


def test_agent_env_api_key_mode(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "api_key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-real")
    cfg = Config.from_env(require_slack=False)
    env = cfg.agent_env()
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-api-real"


def test_agent_env_api_key_mode_placeholder_scrubbed(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "api_key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-...")
    cfg = Config.from_env(require_slack=False)
    assert cfg.agent_env()["ANTHROPIC_API_KEY"] == ""


def test_passthrough_env(monkeypatch):
    monkeypatch.setenv("AGENT_PASSTHROUGH_ENV", "MY_SECRET")
    monkeypatch.setenv("MY_SECRET", "shh")
    cfg = Config.from_env(require_slack=False)
    assert cfg.agent_env()["MY_SECRET"] == "shh"


def test_auth_summary_mentions_missing_token():
    cfg = Config.from_env(require_slack=False)
    assert "UNSET" in cfg.auth_summary()


# ── approval gates ──

def test_gating_defaults_off():
    cfg = Config.from_env(require_slack=False)
    assert cfg.gated_tools == ()
    assert cfg.approvers == frozenset()
    assert cfg.approval_timeout == 3600.0


def test_gated_tools_and_approvers_parsing(monkeypatch):
    monkeypatch.setenv("AGENT_GATED_TOOLS", "mcp__hubspot__*, Write")
    monkeypatch.setenv("AGENT_APPROVERS", "urev1, UREV2")
    monkeypatch.setenv("AGENT_APPROVAL_TIMEOUT", "900")
    cfg = Config.from_env(require_slack=False)
    assert cfg.gated_tools == ("mcp__hubspot__*", "Write")
    assert cfg.approvers == {"UREV1", "UREV2"}
    assert cfg.approval_timeout == 900.0


def test_approval_timeout_floor_and_bad_value(monkeypatch):
    monkeypatch.setenv("AGENT_APPROVAL_TIMEOUT", "1")
    assert Config.from_env(require_slack=False).approval_timeout == 30.0
    monkeypatch.setenv("AGENT_APPROVAL_TIMEOUT", "soon")
    assert Config.from_env(require_slack=False).approval_timeout == 3600.0


def test_can_approve_uses_approver_list(monkeypatch):
    monkeypatch.setenv("AGENT_ALLOWED_USERS", "UASK UREV1")
    monkeypatch.setenv("AGENT_APPROVERS", "UREV1")
    cfg = Config.from_env(require_slack=False)
    assert cfg.can_approve("UREV1")
    assert cfg.can_approve("urev1")       # ids normalize like allowed_users
    assert not cfg.can_approve("UASK")    # may drive the agent, may NOT approve
    assert not cfg.can_approve(None)


def test_can_approve_falls_back_to_allowlist(monkeypatch):
    monkeypatch.setenv("AGENT_ALLOWED_USERS", "UBOSS")
    cfg = Config.from_env(require_slack=False)
    assert cfg.can_approve("UBOSS")
    assert not cfg.can_approve("USTRANGER")


def test_can_approve_open_when_both_lists_empty():
    # mirrors is_authorized's single-operator default; startup warns loudly
    assert Config.from_env(require_slack=False).can_approve("UANYONE")
