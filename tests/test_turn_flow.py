"""Async integration tests for the listener flow, with a fake Slack client and
an injected fake runner — no network, no SDK."""

import asyncio
from pathlib import Path

from slackagent.agent_dir import AgentDefinition
from slackagent.config import Config
from slackagent.engines import TurnResult
from slackagent.sessions import SessionStore
from slackagent.slack.listeners import (
    Deps,
    KeyedLocks,
    classify_message,
    _process,
)


def _cfg(tmp_path, **over):
    defaults = dict(
        slack_bot_token=None, slack_app_token=None,
        agent_dir=tmp_path / "agent",
        sessions_file=tmp_path / "s.json",
        upload_artifacts=False,
    )
    defaults.update(over)
    return Config(**defaults)


class FakeClient:
    def __init__(self):
        self.posted: list[dict] = []
        self.updated: list[dict] = []
        self.reactions: list[tuple] = []
        self._ts = 0

    async def chat_postMessage(self, **kw):
        self._ts += 1
        self.posted.append(kw)
        return {"ts": f"bot.{self._ts}"}

    async def chat_update(self, **kw):
        self.updated.append(kw)
        return {"ok": True}

    async def reactions_add(self, **kw):
        self.reactions.append(("add", kw["name"]))

    async def reactions_remove(self, **kw):
        self.reactions.append(("remove", kw["name"]))

    async def files_upload_v2(self, **kw):
        return {"ok": True}


def _deps(tmp_path, runner, **cfg_over) -> tuple[Deps, FakeClient]:
    store = SessionStore(tmp_path / "s.json")
    store.load()
    deps = Deps(
        config=_cfg(tmp_path, **cfg_over),
        agent_def=AgentDefinition(system_prompt="be brief"),
        store=store,
        bot_user_id="U0BOT",
        turn_runner=runner,
    )
    return deps, FakeClient()


def _dm(text, ts="1.0"):
    return {"channel": "D1", "channel_type": "im", "ts": ts, "user": "U1", "text": text}


# ── classify_message ──

def test_classify_dm_is_explicit(tmp_path):
    deps, _ = _deps(tmp_path, None)
    assert classify_message(_dm("hi"), deps) == "explicit"


def test_classify_ignores_bots_and_bad_subtypes(tmp_path):
    deps, _ = _deps(tmp_path, None)
    assert classify_message({**_dm("hi"), "bot_id": "B1"}, deps) is None
    assert classify_message({**_dm("hi"), "user": "U0BOT"}, deps) is None
    assert classify_message({**_dm("e"), "subtype": "message_changed"}, deps) is None


def test_classify_allows_file_share_and_broadcast(tmp_path):
    deps, _ = _deps(tmp_path, None)
    assert classify_message({**_dm("look"), "subtype": "file_share"}, deps) == "explicit"


async def test_classify_channel_thread_needs_ownership(tmp_path):
    deps, _ = _deps(tmp_path, None)
    ev = {"channel": "C1", "ts": "2.0", "thread_ts": "1.0", "user": "U1", "text": "more"}
    assert classify_message(ev, deps) is None       # not our thread
    await deps.store.touch("C1:1.0")                # owned from first contact…
    assert classify_message(ev, deps) == "passive"  # …even before a session id
    ev_top = {"channel": "C1", "ts": "3.0", "user": "U1", "text": "hi"}
    assert classify_message(ev_top, deps) is None   # top-level needs a mention


# ── KeyedLocks ──

async def test_keyed_locks_serialize_and_evict():
    locks = KeyedLocks()
    order = []

    async def use(name, delay):
        async with locks.hold("k"):
            order.append(name)
            await asyncio.sleep(delay)

    assert locks.busy("k") is False
    await asyncio.gather(use("a", 0.01), use("b", 0))
    assert order == ["a", "b"]
    assert len(locks) == 0  # evicted after release — no unbounded growth


# ── full turn flow ──

async def test_success_flow_posts_reply_and_saves_session(tmp_path):
    calls = []

    async def runner(**kw):
        calls.append(kw)
        await kw["on_event"](__import__("slackagent.engines", fromlist=["TurnEvent"]).TurnEvent("started", session_id="s-1"))
        return TurnResult(success=True, text="**bold** answer", session_id="s-1")

    deps, client = _deps(tmp_path, runner)
    await _process(deps, client, _dm("hello there"), explicit=True)

    # prompt intact + provenance trailer appended (never prepended: a leading
    # line would break /command detection)
    assert calls[0]["prompt"].startswith("hello there\n\n[Slack context: from user U1 in a DM, ")
    assert calls[0]["resume_session_id"] is None
    assert deps.store.get("D1") == "s-1"
    # status message finalized to the (mrkdwn-converted) answer
    assert client.updated[-1]["text"] == "*bold* answer"
    assert ("add", "white_check_mark") in client.reactions


async def test_second_message_resumes_session(tmp_path):
    seen_resumes = []

    async def runner(**kw):
        seen_resumes.append(kw["resume_session_id"])
        return TurnResult(success=True, text="ok", session_id="s-2")

    deps, client = _deps(tmp_path, runner)
    await deps.store.set("D1", "s-1")
    await _process(deps, client, _dm("again"), explicit=True)
    assert seen_resumes == ["s-1"]


async def test_stale_resume_retries_fresh_and_recovers(tmp_path):
    calls = []

    async def runner(**kw):
        calls.append(kw["resume_session_id"])
        if kw["resume_session_id"]:
            # dead before init: no session id at all — the stale-resume signature
            return TurnResult(success=False, error="ProcessError: exit 1", session_id=None)
        return TurnResult(success=True, text="fresh!", session_id="s-new")

    deps, client = _deps(tmp_path, runner)
    await deps.store.set("D1", "s-stale")
    await _process(deps, client, _dm("hi"), explicit=True)

    assert calls == ["s-stale", None]          # retried exactly once, fresh
    assert deps.store.get("D1") == "s-new"     # conversation not bricked
    assert client.updated[-1]["text"] == "fresh!"


async def test_genuine_failure_reports_error_no_retry(tmp_path):
    calls = []

    async def runner(**kw):
        calls.append(1)
        # init happened (session_id present) → NOT a stale-resume case
        return TurnResult(success=False, error="agent ended with: error_max_turns",
                          session_id="s-3")

    deps, client = _deps(tmp_path, runner)
    await deps.store.set("D1", "s-1")
    await _process(deps, client, _dm("hi"), explicit=True)

    assert len(calls) == 1
    assert "Run failed" in client.updated[-1]["text"]
    assert ("add", "x") in client.reactions
    assert deps.store.get("D1") == "s-3"  # session still saved for context


async def test_new_meta_clears_but_keeps_ownership(tmp_path):
    deps, client = _deps(tmp_path, None)
    key = "C1:1.0"
    await deps.store.set(key, "s-1")
    ev = {"channel": "C1", "ts": "2.0", "thread_ts": "1.0", "user": "U1",
          "text": "<@U0BOT> !new"}
    await _process(deps, client, ev, explicit=True)
    assert deps.store.get(key) is None
    assert deps.store.owns(key) is True
    assert "forgotten" in client.posted[-1]["text"]


async def test_unauthorized_explicit_gets_notice_passive_silent(tmp_path):
    deps, client = _deps(tmp_path, None, allowed_users=frozenset({"UBOSS"}))
    await _process(deps, client, _dm("hi"), explicit=True)
    assert "allowlist" in client.posted[-1]["text"]
    n = len(client.posted)
    ev = {"channel": "C1", "ts": "2.0", "thread_ts": "1.0", "user": "U1", "text": "hi"}
    await _process(deps, client, ev, explicit=False)
    assert len(client.posted) == n  # silent


async def test_stale_retry_failure_keeps_memory(tmp_path):
    async def runner(**kw):
        # both attempts die pre-init (e.g. auth outage)
        return TurnResult(success=False, error="ProcessError: exit 1", session_id=None)

    deps, client = _deps(tmp_path, runner)
    await deps.store.set("D1", "s-precious")
    await _process(deps, client, _dm("hi"), explicit=True)
    # never destroy memory on a failed recovery — next message can still resume
    assert deps.store.get("D1") == "s-precious"
    assert "Run failed" in client.updated[-1]["text"]


async def test_help_mention_does_not_capture_thread(tmp_path):
    deps, client = _deps(tmp_path, None)
    ev = {"channel": "C1", "ts": "5.0", "user": "U1", "text": "<@U0BOT> !help"}
    await _process(deps, client, ev, explicit=True)
    assert deps.store.owns("C1:5.0") is False  # humans keep their thread
    follow = {"channel": "C1", "ts": "6.0", "thread_ts": "5.0", "user": "U1", "text": "thanks"}
    assert classify_message(follow, deps) is None


async def test_leave_releases_channel_thread(tmp_path):
    async def runner(**kw):
        return TurnResult(success=True, text="ok", session_id="s-1")

    deps, client = _deps(tmp_path, runner)
    ev = {"channel": "C1", "ts": "5.0", "user": "U1", "text": "<@U0BOT> do a thing"}
    await _process(deps, client, ev, explicit=True)
    assert deps.store.owns("C1:5.0") is True

    leave = {"channel": "C1", "ts": "6.0", "thread_ts": "5.0", "user": "U1",
             "text": "<@U0BOT> !leave"}
    await _process(deps, client, leave, explicit=True)
    assert deps.store.owns("C1:5.0") is False
    follow = {"channel": "C1", "ts": "7.0", "thread_ts": "5.0", "user": "U1", "text": "more"}
    assert classify_message(follow, deps) is None
    assert "Left this thread" in client.posted[-1]["text"]


async def test_explicit_contact_claims_thread(tmp_path):
    async def runner(**kw):
        return TurnResult(success=True, text="on it", session_id="s-9")

    deps, client = _deps(tmp_path, runner)
    ev = {"channel": "C1", "ts": "5.0", "user": "U1", "text": "<@U0BOT> do a thing"}
    await _process(deps, client, ev, explicit=True)
    # owned immediately → replies in the new thread are classified passive
    follow = {"channel": "C1", "ts": "6.0", "thread_ts": "5.0", "user": "U1", "text": "more"}
    assert classify_message(follow, deps) == "passive"
