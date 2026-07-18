from slackagent.agent_dir import AgentDefinition, CommandInfo, SkillInfo
from slackagent.config import Config
from slackagent.engines.claude_code import build_system_prompt
from slackagent.slack.listeners import (
    SeenEvents,
    format_slack_context,
    help_text,
    parse_input,
    reply_thread_ts,
    strip_mentions,
)


def _cfg(**over):
    defaults = dict(
        slack_bot_token=None, slack_app_token=None,
        agent_dir=__import__("pathlib").Path("/tmp/agent"),
        sessions_file=__import__("pathlib").Path("/tmp/s.json"),
    )
    defaults.update(over)
    return Config(**defaults)


# ── strip_mentions ──

def test_strip_mentions_bot_only():
    assert strip_mentions("<@U0BOT> hi <@U0OTHER>", "U0BOT") == "hi <@U0OTHER>"


def test_strip_mentions_all_when_unknown():
    assert strip_mentions("<@U0BOT> hi <@U0OTHER|nick>").strip() == "hi"


def test_strip_mentions_preserves_multiline_code():
    src = "<@U0BOT> fix this:\n```python\ndef add(a, b):\n    return a - b\n```\ndone?"
    out = strip_mentions(src, "U0BOT")
    assert "```python\ndef add(a, b):\n    return a - b\n```" in out
    assert out.endswith("done?")


# ── parse_input ──

def test_parse_plain_prompt():
    p = parse_input("  write me a haiku  ")
    assert (p.kind, p.prompt) == ("prompt", "write me a haiku")


def test_parse_empty():
    assert parse_input("").kind == "empty"
    assert parse_input("   ").kind == "empty"
    assert parse_input("!").kind == "empty"


def test_parse_meta_commands():
    assert parse_input("!help").meta == "help"
    assert parse_input("!NEW").meta == "new"
    assert parse_input("!reset").meta == "new"
    assert parse_input("!status").meta == "status"


def test_bang_maps_to_slash_command():
    p = parse_input("!brief eco bottles")
    assert (p.kind, p.prompt) == ("prompt", "/brief eco bottles")
    assert parse_input("!plan").prompt == "/plan"


def test_bang_command_with_multiline_args():
    p = parse_input("!post announcement:\nline two\n  indented")
    assert p.kind == "prompt"
    assert p.prompt == "/post announcement:\nline two\n  indented"
    # newline right after the command word also splits correctly
    assert parse_input("!brief\ntopic here").prompt == "/brief topic here"


def test_plain_multiline_prompt_untouched():
    p = parse_input("fix:\n```\ncode\n```")
    assert p.prompt == "fix:\n```\ncode\n```"


def test_literal_slash_passes_through():
    p = parse_input("/brief eco bottles")
    assert (p.kind, p.prompt) == ("prompt", "/brief eco bottles")


# ── reply_thread_ts / session keys ──

def test_reply_in_channel_starts_thread():
    ev = {"channel": "C1", "ts": "111.1"}
    assert reply_thread_ts(ev) == "111.1"


def test_reply_in_existing_thread_stays_there():
    ev = {"channel": "C1", "ts": "222.2", "thread_ts": "111.1"}
    assert reply_thread_ts(ev) == "111.1"


def test_reply_in_dm_top_level_is_unthreaded():
    ev = {"channel": "D1", "ts": "111.1", "channel_type": "im"}
    assert reply_thread_ts(ev) is None


def test_reply_in_dm_thread_stays_threaded():
    ev = {"channel": "D1", "ts": "222.2", "thread_ts": "111.1", "channel_type": "im"}
    assert reply_thread_ts(ev) == "111.1"


# ── dedup ──

def test_seen_events_claims_once():
    seen = SeenEvents(maxlen=3)
    assert seen.claim("a") is True
    assert seen.claim("a") is False
    assert seen.claim("b") is True


def test_seen_events_bounded():
    seen = SeenEvents(maxlen=2)
    seen.claim("a"), seen.claim("b"), seen.claim("c")
    assert seen.claim("a") is True  # evicted, claimable again


# ── help text ──

def test_help_lists_commands_skills_builtins():
    agent = AgentDefinition(
        system_prompt="x",
        commands=(CommandInfo("brief", "write a brief"),),
        skills=(SkillInfo("brand-voice", "apply the voice"),),
    )
    text = help_text(agent, _cfg(agent_name="marka"))
    assert "marka" in text
    assert "`!brief` — write a brief" in text
    assert "brand-voice" in text
    assert "`!new`" in text and "`!help`" in text
    assert "!reset" not in text  # hidden alias


# ── provenance trailer ──

def test_slack_context_plain_no_ping_tokens():
    line = format_slack_context("U123", "C456")
    assert line.startswith("[Slack context: from user U123 in channel C456, 20")
    assert "<@" not in line and "<#" not in line  # must never ping when quoted


def test_slack_context_dm_and_unknown_user():
    assert " in a DM, " in format_slack_context("U1", "D999")
    assert "from an unknown user" in format_slack_context(None, "C1")


# ── system prompt assembly (runner) ──

def test_system_prompt_append_mode_keeps_preset():
    sp = build_system_prompt(_cfg(), "You are Marka.")
    assert sp["type"] == "preset" and sp["preset"] == "claude_code"
    assert "You are Marka." in sp["append"]
    assert "Slack" in sp["append"]  # operating-context header present


def test_system_prompt_append_mode_without_agent_prompt():
    sp = build_system_prompt(_cfg(), None)
    assert sp["type"] == "preset"
    assert "Slack" in sp["append"]


def test_system_prompt_replace_mode_is_verbatim():
    cfg = _cfg(system_prompt_mode="replace")
    assert build_system_prompt(cfg, "ONLY THIS") == "ONLY THIS"


def test_system_prompt_replace_mode_empty_falls_back_to_preset():
    cfg = _cfg(system_prompt_mode="replace")
    sp = build_system_prompt(cfg, None)
    assert sp["type"] == "preset"
