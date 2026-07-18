"""Native engine tests — fake OpenAI-compatible client, no network, no MCP."""

import json
from types import SimpleNamespace

from slackagent.agent_dir import (
    AgentDefinition,
    CommandInfo,
    EngineConfig,
    SkillInfo,
    load_engine_config,
)
from slackagent.config import Config
from slackagent.engines import run_turn as dispatch_run_turn
from slackagent.engines.native import (
    expand_command,
    run_turn,
    trim_history,
)
from slackagent.engines.tools import build_tools, filter_tools
from slackagent.gates import Decision


def _cfg(tmp_path, **over):
    (tmp_path / "agent").mkdir(exist_ok=True)
    defaults = dict(
        slack_bot_token=None, slack_app_token=None,
        agent_dir=tmp_path / "agent",
        sessions_file=tmp_path / "s.json",
        transcripts_dir=tmp_path / "transcripts",
    )
    defaults.update(over)
    return Config(**defaults)


def _agent(**over):
    defaults = dict(
        system_prompt="be brief",
        engine=EngineConfig(engine="native", model="test-model"),
    )
    defaults.update(over)
    return AgentDefinition(**defaults)


def _text_response(text):
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=text, tool_calls=None))])


def _tool_response(name, arguments, call_id="tc1"):
    tc = SimpleNamespace(id=call_id, function=SimpleNamespace(
        name=name, arguments=json.dumps(arguments)))
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=None, tool_calls=[tc]))])


class FakeProvider:
    """Scripted stand-in for AsyncOpenAI: returns queued responses in order.

    Snapshots the messages arg — a real client serializes at call time, and
    the engine mutates its live list between calls."""

    def __init__(self, script):
        self.calls: list[dict] = []
        self._script = list(script)

        async def create(**kw):
            kw = dict(kw)
            kw["messages"] = [dict(m) for m in kw["messages"]]
            self.calls.append(kw)
            return self._script.pop(0)

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))


async def _noop(ev):
    pass


class EventLog:
    def __init__(self):
        self.events = []

    async def __call__(self, ev):
        self.events.append(ev)


# ── plain turns ──

async def test_text_turn_succeeds_and_persists_transcript(tmp_path):
    config, agent = _cfg(tmp_path), _agent()
    provider = FakeProvider([_text_response("hello from BYOK")])
    events = EventLog()

    result = await run_turn(prompt="hi", config=config, agent_def=agent,
                            on_event=events, client=provider)
    assert result.success and result.text == "hello from BYOK"
    assert result.session_id

    saved = json.loads((config.transcripts_dir / f"{result.session_id}.json").read_text())
    roles = [m["role"] for m in saved["messages"]]
    assert roles == ["user", "assistant"]          # system prompt NOT persisted
    assert provider.calls[0]["model"] == "test-model"
    assert [e.kind for e in events.events][0] == "started"


async def test_resume_replays_history(tmp_path):
    config, agent = _cfg(tmp_path), _agent()
    p1 = FakeProvider([_text_response("first answer")])
    r1 = await run_turn(prompt="first", config=config, agent_def=agent,
                        on_event=_noop, client=p1)

    p2 = FakeProvider([_text_response("second answer")])
    r2 = await run_turn(prompt="second", config=config, agent_def=agent,
                        on_event=_noop, client=p2, resume_session_id=r1.session_id)
    assert r2.session_id == r1.session_id
    sent = p2.calls[0]["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert sent[1]["content"].startswith("first")


async def test_tool_call_roundtrip_writes_file(tmp_path):
    config, agent = _cfg(tmp_path), _agent()
    provider = FakeProvider([
        _tool_response("Write", {"file_path": "workspace/brief.md", "content": "# Brief"}),
        _text_response("wrote the brief"),
    ])
    result = await run_turn(prompt="make a brief", config=config, agent_def=agent,
                            on_event=_noop, client=provider)
    assert result.success
    assert (config.agent_dir / "workspace" / "brief.md").read_text() == "# Brief"
    assert result.files_written and result.files_written[0].endswith("brief.md")
    # second request carries the assistant tool_calls + tool result
    roles = [m["role"] for m in provider.calls[1]["messages"]]
    assert roles[-2:] == ["assistant", "tool"]
    assert "tools" in provider.calls[0]


async def test_bash_tool_executes(tmp_path):
    config, agent = _cfg(tmp_path), _agent()
    provider = FakeProvider([
        _tool_response("Bash", {"command": "echo native-ok"}),
        _text_response("done"),
    ])
    result = await run_turn(prompt="run it", config=config, agent_def=agent,
                            on_event=_noop, client=provider)
    assert result.success
    tool_msg = provider.calls[1]["messages"][-1]
    assert tool_msg["role"] == "tool" and "native-ok" in tool_msg["content"]


async def test_bash_scrubs_credentials_from_subprocess(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-real")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-secret")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-secret")
    config = _cfg(tmp_path)
    agent = _agent(engine=EngineConfig(engine="native", model="m",
                                       api_key_env="OPENROUTER_API_KEY"))
    provider = FakeProvider([
        _tool_response("Bash", {"command":
            "echo T=$CLAUDE_CODE_OAUTH_TOKEN K=$OPENROUTER_API_KEY S=$TAVILY_API_KEY"}),
        _text_response("done"),
    ])
    await run_turn(prompt="leak?", config=config, agent_def=agent,
                   on_event=_noop, client=provider)
    out = provider.calls[1]["messages"][-1]["content"]
    assert "sk-ant-oat01-real" not in out
    assert "sk-or-secret" not in out
    assert "tvly-secret" not in out
    assert "T= K= S=" in out  # all three blanked in the subprocess env


async def test_path_escape_is_refused(tmp_path):
    config, agent = _cfg(tmp_path), _agent()
    provider = FakeProvider([
        _tool_response("Write", {"file_path": "../evil.txt", "content": "x"}),
        _text_response("ok"),
    ])
    result = await run_turn(prompt="try", config=config, agent_def=agent,
                            on_event=_noop, client=provider)
    assert result.success
    assert not (tmp_path / "evil.txt").exists()
    tool_msg = provider.calls[1]["messages"][-1]
    assert "outside the agent directory" in tool_msg["content"]
    assert not result.files_written


# ── gates in the native dispatch ──

async def test_gated_tool_denial_is_model_visible(tmp_path):
    config = _cfg(tmp_path, gated_tools=("Write",))
    agent = _agent()

    async def gate(tool, tool_input):
        assert tool == "Write"
        return Decision(approved=False, by="UREV1", reason="denied by Slack user UREV1")

    provider = FakeProvider([
        _tool_response("Write", {"file_path": "workspace/x.md", "content": "x"}),
        _text_response("understood, not writing"),
    ])
    result = await run_turn(prompt="write", config=config, agent_def=agent,
                            on_event=_noop, client=provider, tool_gate=gate)
    assert result.success
    assert not (config.agent_dir / "workspace" / "x.md").exists()
    tool_msg = provider.calls[1]["messages"][-1]
    assert tool_msg["content"].startswith("PERMISSION DENIED")
    assert "UREV1" in tool_msg["content"]


async def test_gate_crash_fails_closed(tmp_path):
    config = _cfg(tmp_path, gated_tools=("Write",))

    async def gate(tool, tool_input):
        raise RuntimeError("slack down")

    provider = FakeProvider([
        _tool_response("Write", {"file_path": "workspace/x.md", "content": "x"}),
        _text_response("ok"),
    ])
    result = await run_turn(prompt="write", config=config, agent_def=_agent(),
                            on_event=_noop, client=provider, tool_gate=gate)
    assert result.success
    assert not (config.agent_dir / "workspace" / "x.md").exists()
    assert "PERMISSION DENIED" in provider.calls[1]["messages"][-1]["content"]


async def test_approved_gate_runs_tool(tmp_path):
    config = _cfg(tmp_path, gated_tools=("Write",))

    async def gate(tool, tool_input):
        return Decision(approved=True, by="UREV1")

    provider = FakeProvider([
        _tool_response("Write", {"file_path": "workspace/x.md", "content": "approved!"}),
        _text_response("done"),
    ])
    result = await run_turn(prompt="write", config=config, agent_def=_agent(),
                            on_event=_noop, client=provider, tool_gate=gate)
    assert result.success
    assert (config.agent_dir / "workspace" / "x.md").read_text() == "approved!"


# ── failure shapes ──

async def test_missing_model_fails_clearly(tmp_path):
    agent = _agent(engine=EngineConfig(engine="native", model=""))
    result = await run_turn(prompt="hi", config=_cfg(tmp_path), agent_def=agent,
                            on_event=_noop, client=FakeProvider([]),
                            resume_session_id="s-existing")
    assert not result.success and "model" in (result.error or "")
    # config errors must NOT look like a stale resume (session_id=None), or the
    # listener retries fresh and posts a misleading "session unavailable".
    assert result.session_id == "s-existing"


async def test_injected_client_is_not_closed(tmp_path):
    """The turn closes only a client IT built; an injected one is the caller's."""
    provider = FakeProvider([_text_response("ok")])
    closed = []
    provider.close = lambda: closed.append(True)  # would fail if awaited/called
    await run_turn(prompt="hi", config=_cfg(tmp_path), agent_def=_agent(),
                   on_event=_noop, client=provider)
    assert closed == []  # never touched an injected client


async def test_missing_key_fails_clearly(tmp_path):
    agent = _agent(engine=EngineConfig(
        engine="native", model="m", api_key_env="DEFINITELY_UNSET_KEY_XYZ"))
    result = await run_turn(prompt="hi", config=_cfg(tmp_path), agent_def=agent,
                            on_event=_noop)  # no injected client → key required
    assert not result.success
    assert "DEFINITELY_UNSET_KEY_XYZ" in (result.error or "")


async def test_max_turns_exhaustion_fails_with_session(tmp_path):
    config = _cfg(tmp_path, max_turns=2)
    provider = FakeProvider([
        _tool_response("ListFiles", {}, call_id="a"),
        _tool_response("ListFiles", {}, call_id="b"),
    ])
    result = await run_turn(prompt="loop", config=config, agent_def=_agent(),
                            on_event=_noop, client=provider)
    assert not result.success
    assert "max turns" in (result.error or "")
    assert result.session_id  # listener must NOT mistake this for a stale resume


async def test_provider_error_keeps_session_id(tmp_path):
    class Exploding:
        def __init__(self):
            async def create(**kw):
                raise RuntimeError("429 too many requests")
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))

    result = await run_turn(prompt="hi", config=_cfg(tmp_path), agent_def=_agent(),
                            on_event=_noop, client=Exploding())
    assert not result.success and "429" in (result.error or "")
    assert result.session_id


async def test_dispatcher_routes_native(tmp_path):
    # No model configured → the native engine's own error proves the routing.
    agent = _agent(engine=EngineConfig(engine="native", model=""))
    result = await dispatch_run_turn(prompt="hi", config=_cfg(tmp_path),
                                     agent_def=agent, on_event=_noop)
    assert not result.success and "agent.yaml" in (result.error or "")


# ── prompt/command/history helpers ──

def test_expand_command_substitutes_arguments():
    cmds = (CommandInfo(name="brief", body="Write a brief about: $ARGUMENTS"),)
    out = expand_command("/brief eco bottles\n\n[Slack context: x]", cmds)
    assert out == "Write a brief about: eco bottles\n\n[Slack context: x]"


def test_expand_command_appends_when_no_placeholder():
    cmds = (CommandInfo(name="plan", body="Make a plan."),)
    assert expand_command("/plan Q3 launch", cmds) == "Make a plan.\n\nQ3 launch"


def test_expand_command_unknown_passthrough():
    assert expand_command("/nope args", ()) == "/nope args"
    assert expand_command("plain prompt", ()) == "plain prompt"


def test_trim_history_cuts_at_user_boundary():
    history = [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": None, "tool_calls": [{}]},
        {"role": "tool", "content": "r"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "b"},
        {"role": "assistant", "content": "fin"},
    ]
    trimmed = trim_history(history, 3)
    # naive slice would start at a dangling tool/assistant message
    assert trimmed[0]["role"] == "user" and trimmed[0]["content"] == "b"


# ── tool filtering & skills ──

def test_filter_tools_disallow_and_patterns(tmp_path):
    config = _cfg(tmp_path, disallowed_tools=("Bash",))
    tools = build_tools(config, _agent(), [])
    names = {t.name for t in filter_tools(tools, config)}
    assert "Bash" not in names and "Read" in names

    config2 = _cfg(tmp_path, allowed_tools=("Read", "Write", "mcp__crm__*"))
    names2 = {t.name for t in filter_tools(build_tools(config2, _agent(), []), config2)}
    assert names2 == {"Read", "Write"}


async def test_skills_surface_and_load(tmp_path):
    skill_md = tmp_path / "SKILL.md"
    skill_md.write_text("---\nname: brand-voice\n---\nAlways sound confident.")
    agent = _agent(skills=(SkillInfo(name="brand-voice", description="tone rules",
                                     path=str(skill_md)),))
    config = _cfg(tmp_path)
    provider = FakeProvider([
        _tool_response("ReadSkill", {"name": "brand-voice"}),
        _text_response("done"),
    ])
    result = await run_turn(prompt="post something", config=config, agent_def=agent,
                            on_event=_noop, client=provider)
    assert result.success
    assert "brand-voice" in provider.calls[0]["messages"][0]["content"]  # indexed in system prompt
    assert "confident" in provider.calls[1]["messages"][-1]["content"]   # loaded on demand


# ── agent.yaml parsing ──

def test_engine_config_defaults_without_file(tmp_path):
    cfg = load_engine_config(tmp_path)
    assert cfg.engine == "claude-code"


def test_engine_config_parses_flat_yaml(tmp_path):
    (tmp_path / "agent.yaml").write_text(
        "# which brain runs this agent\n"
        "engine: native\n"
        "model: anthropic/claude-sonnet-5   # via openrouter\n"
        "base_url: https://openrouter.ai/api/v1/\n"
        "api_key_env: OPENROUTER_API_KEY\n"
        "temperature: 0.3\n"
    )
    cfg = load_engine_config(tmp_path)
    assert cfg.engine == "native"
    assert cfg.model == "anthropic/claude-sonnet-5"
    assert cfg.base_url == "https://openrouter.ai/api/v1"  # trailing slash stripped
    assert cfg.api_key_env == "OPENROUTER_API_KEY"
    assert cfg.temperature == 0.3
    assert "openrouter.ai" in cfg.describe()


def test_engine_config_typo_falls_back_to_claude(tmp_path):
    (tmp_path / "agent.yaml").write_text("engine: gpt\nmodel: x\n")
    assert load_engine_config(tmp_path).engine == "claude-code"
