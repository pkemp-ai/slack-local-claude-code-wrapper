"""
Slack event listeners: the bridge between Slack conversations and agent turns.

Interaction model
-----------------
- DM the bot → every message is handled; one rolling session per DM.
- @mention it in a channel → starts a thread; the thread is one session, and
  further replies in that thread are handled WITHOUT needing another @mention.
- `!name args` runs the agent's slash command /name (Slack reserves the real
  "/" prefix for its own slash commands, so we use "!"). The Claude engine
  expands these; the native engine expands them from the same command files.
- Built-ins the wrapper answers itself: !help, !new (fresh session), !leave,
  !status.

Robustness notes
----------------
- app_mention AND message.channels both fire for a mention in a channel we
  watch — a bounded seen-set dedupes on (channel, ts).
- Handlers spawn a task and return immediately so Bolt's listener pool never
  blocks on a multi-minute agent run.
- One run at a time per conversation (refcounted per-key lock, queued in
  order) and a global concurrency cap (semaphore).
- A conversation is "owned" from its first real prompt (SessionStore.touch —
  a stray `!help` mention doesn't capture a human thread), so replies sent
  while the first turn is still running queue up instead of being dropped.
  `!new` keeps ownership while forgetting memory; `!leave` gives the thread
  back to the humans.
- Approval gates (AGENT_GATED_TOOLS): a gated tool call parks its turn on a
  Slack Approve/Deny message (see slack/approvals.py). The wait releases the
  global semaphore — other conversations keep running — but keeps the
  conversation lock, since that thread really is mid-turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from ..agent_dir import AgentDefinition
from ..config import Config
from ..engines import TurnEvent, TurnResult, run_turn, uploadable_files
from ..gates import GateRegistry
from ..sessions import SessionStore, session_key
from . import approvals
from .format import chunk_message, md_to_mrkdwn

log = logging.getLogger("slackagent")

META_COMMANDS = {
    "help": "show what this agent can do",
    "new": "forget this conversation and start fresh",
    "reset": None,  # alias of new; hidden from help
    "leave": "leave this thread — I stop answering plain replies here",
    "status": "bot health: auth mode, model, conversations",
}

# message subtypes that still carry a real user message we should answer
_OK_SUBTYPES = {None, "file_share", "thread_broadcast"}


# ── pure helpers (unit-tested) ───────────────────────────────────────────────

def strip_mentions(text: str, bot_user_id: str | None = None) -> str:
    """Remove <@U…> mention tokens (all of them if bot_user_id is None).

    Only the tokens are touched — newlines, indentation, and code blocks in
    the rest of the message pass through to the agent untouched.
    """
    if bot_user_id:
        text = re.sub(rf"<@{re.escape(bot_user_id)}(\|[^>]*)?>", " ", text)
    else:
        text = re.sub(r"<@[A-Z0-9]+(\|[^>]*)?>", " ", text)
    return text.strip()


@dataclass(frozen=True)
class ParsedInput:
    kind: str          # "empty" | "meta" | "prompt"
    meta: str = ""     # for kind == "meta": "help" | "new" | "status"
    prompt: str = ""   # for kind == "prompt": text handed to the agent


def parse_input(text: str) -> ParsedInput:
    """Classify a Slack message: wrapper built-in, agent command, or plain prompt.

    `!word rest` maps to the Claude Code slash command `/word rest` unless
    `word` is a wrapper built-in. A literal leading `/` passes through as-is
    (Slack swallows those in the composer, but API/paste paths still work).
    """
    text = text.strip()
    if not text:
        return ParsedInput("empty")
    if text.startswith("!"):
        parts = text[1:].split(None, 1)  # any whitespace — the args may be multi-line
        if not parts:
            return ParsedInput("empty")
        word = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""
        if word in META_COMMANDS:
            meta = "new" if word == "reset" else word
            return ParsedInput("meta", meta=meta)
        return ParsedInput("prompt", prompt=f"/{word} {rest}".strip())
    return ParsedInput("prompt", prompt=text)


def reply_thread_ts(event: dict) -> str | None:
    """Where replies go. Channels: thread under the message. DM: top level,
    unless the user is already inside a DM thread."""
    thread_ts = event.get("thread_ts")
    if thread_ts:
        return thread_ts
    if event.get("channel_type") == "im" or str(event.get("channel", "")).startswith("D"):
        return None  # top-level DM: reply as plain messages, one rolling session
    return event.get("ts")


def engine_status(agent_def: AgentDefinition, config: Config) -> str:
    """One line for !status / startup logs: which brain, and is it usable."""
    eng = agent_def.engine
    if eng.engine == "native":
        import os
        key = (os.getenv(eng.api_key_env) or "").strip()
        key_state = "set" if key and not key.endswith("...") else "UNSET"
        return f"{eng.describe()} · key ${eng.api_key_env} {key_state}"
    return f"claude-code · {config.model or 'default model'} · {config.auth_summary()}"


def help_text(agent_def: AgentDefinition, config: Config) -> str:
    lines = [f"*{config.agent_name}* — a self-hosted AI agent living in Slack."]
    lines.append("Talk to me in plain language, or use a command:")
    if agent_def.commands:
        lines.append("")
        lines.append("*Commands* (from `.claude/commands/`):")
        for cmd in agent_def.commands:
            desc = f" — {cmd.description}" if cmd.description else ""
            lines.append(f"  `!{cmd.name}`{desc}")
    if agent_def.skills:
        lines.append("")
        lines.append("*Skills* I apply automatically when relevant:")
        for skill in agent_def.skills:
            desc = f" — {skill.description}" if skill.description else ""
            lines.append(f"  • *{skill.name}*{desc}")
    lines.append("")
    lines.append("*Built-ins:*")
    for name, desc in META_COMMANDS.items():
        if desc:
            lines.append(f"  `!{name}` — {desc}")
    return "\n".join(lines)


class SeenEvents:
    """Bounded set for event dedup (mention events arrive twice; Slack retries)."""

    def __init__(self, maxlen: int = 500):
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._maxlen = maxlen

    def claim(self, key: str) -> bool:
        """True the first time a key is seen; False on duplicates."""
        if key in self._seen:
            return False
        self._seen[key] = None
        while len(self._seen) > self._maxlen:
            self._seen.popitem(last=False)
        return True


class KeyedLocks:
    """Per-conversation locks that evict themselves when no one needs them.

    Refcounted so a lock object is only dropped when neither held nor awaited —
    a plain dict of Locks would either grow forever or race on eviction.
    """

    def __init__(self):
        self._entries: dict[str, list] = {}  # key -> [lock, refcount]

    def busy(self, key: str) -> bool:
        entry = self._entries.get(key)
        return bool(entry) and entry[0].locked()

    @contextlib.asynccontextmanager
    async def hold(self, key: str):
        entry = self._entries.setdefault(key, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] <= 0:
                self._entries.pop(key, None)

    def __len__(self) -> int:
        return len(self._entries)


# ── runtime wiring ───────────────────────────────────────────────────────────

@dataclass
class Deps:
    config: Config
    agent_def: AgentDefinition
    store: SessionStore
    bot_user_id: str | None = None
    started_at: float = field(default_factory=time.time)
    seen: SeenEvents = field(default_factory=SeenEvents)
    locks: KeyedLocks = field(default_factory=KeyedLocks)
    gates: GateRegistry = field(default_factory=GateRegistry)
    semaphore: asyncio.Semaphore = None  # type: ignore[assignment]
    # Injectable for tests; production uses the engine dispatcher (engines/).
    turn_runner: Callable[..., Awaitable[TurnResult]] = run_turn

    def __post_init__(self):
        if self.semaphore is None:
            self.semaphore = asyncio.Semaphore(self.config.max_concurrent)


def classify_message(event: dict, deps: Deps) -> str | None:
    """How a `message` event should be handled: "explicit" (DM), "passive"
    (reply in a thread we own), or None (ignore)."""
    if event.get("subtype") not in _OK_SUBTYPES:
        return None
    if event.get("bot_id"):
        return None
    user = event.get("user")
    if not user or user == deps.bot_user_id:
        return None
    if event.get("channel_type") == "im":
        return "explicit"
    thread_ts = event.get("thread_ts")
    if not thread_ts:
        return None  # top-level channel messages need an @mention
    if not deps.store.owns(session_key(event["channel"], thread_ts)):
        return None
    return "passive"


class StatusPoster:
    """One evolving status message per run, throttled to avoid rate limits."""

    def __init__(self, client, channel: str, thread_ts: str | None, min_interval: float = 2.0):
        self._client = client
        self._channel = channel
        self._thread_ts = thread_ts
        self._min_interval = min_interval
        self._last = 0.0
        self.ts: str | None = None

    async def start(self, text: str) -> None:
        try:
            resp = await self._client.chat_postMessage(
                channel=self._channel, thread_ts=self._thread_ts, text=text
            )
            self.ts = resp.get("ts")
            self._last = time.monotonic()
        except Exception:
            log.exception("failed to post status message")

    async def update(self, text: str, *, force: bool = False) -> None:
        if not self.ts:
            return
        now = time.monotonic()
        if not force and now - self._last < self._min_interval:
            return
        self._last = now
        try:
            await self._client.chat_update(channel=self._channel, ts=self.ts, text=text)
        except Exception:
            log.debug("status update failed", exc_info=True)

    async def finalize(self, text: str) -> bool:
        """Replace the status message with final text. Returns success."""
        if not self.ts:
            return False
        try:
            await self._client.chat_update(channel=self._channel, ts=self.ts, text=text)
            return True
        except Exception:
            log.debug("status finalize failed", exc_info=True)
            return False


def format_slack_context(user: str | None, channel: str) -> str:
    """The provenance trailer appended to every prompt. Deliberately plain
    (no <@…>/<#…> tokens): if the agent later quotes it — or a memory file
    citing it — back into Slack, nothing gets pinged."""
    who = f"user {user}" if user else "an unknown user"
    where = "a DM" if channel.startswith("D") else f"channel {channel}"
    return f"[Slack context: from {who} in {where}, {time.strftime('%Y-%m-%d')}]"


def _snippet(text: str, limit: int = 140) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def _react(client, channel: str, ts: str, name: str, *, add: bool) -> None:
    try:
        if add:
            await client.reactions_add(channel=channel, timestamp=ts, name=name)
        else:
            await client.reactions_remove(channel=channel, timestamp=ts, name=name)
    except Exception:
        pass  # reactions are decoration; never fail a run over them


def register(app, deps: Deps) -> None:
    approvals.register(app, gates=deps.gates, config=deps.config)

    @app.event("app_mention")
    async def on_mention(event, client):
        # Never answer other bots (or our own echoes) — two bots mentioning
        # each other with open allowlists would loop forever.
        if event.get("bot_id") or not event.get("user") or event.get("user") == deps.bot_user_id:
            return
        _spawn(deps, client, event, explicit=True)

    @app.event("message")
    async def on_message(event, client):
        kind = classify_message(event, deps)
        if kind is None:
            return
        _spawn(deps, client, event, explicit=(kind == "explicit"))


def _spawn(deps: Deps, client, event: dict, *, explicit: bool) -> None:
    """Claim the event and process it in the background so Bolt's listener
    returns immediately."""
    channel, ts = event.get("channel"), event.get("ts")
    if not channel or not ts:
        return
    if not deps.seen.claim(f"{channel}:{ts}"):
        return
    task = asyncio.create_task(_process(deps, client, event, explicit=explicit))
    task.add_done_callback(_log_task_error)


def _log_task_error(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception():
        log.error("message task crashed", exc_info=task.exception())


def _post_soon(client, channel: str, thread_ts: str | None, text: str) -> None:
    """Fire-and-forget post: never awaited between a lock check and its
    acquisition (would break FIFO), never able to kill the caller."""
    task = asyncio.create_task(
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)
    )
    task.add_done_callback(_log_task_error)


async def _process(deps: Deps, client, event: dict, *, explicit: bool) -> None:
    config = deps.config
    channel, user = event["channel"], event.get("user")
    thread = reply_thread_ts(event)
    key = session_key(channel, thread)

    async def reply(text: str) -> None:
        await client.chat_postMessage(channel=channel, thread_ts=thread, text=text)

    if not config.is_authorized(user):
        # Stay silent for passive thread traffic; answer direct approaches once.
        if explicit:
            await reply(
                ":no_entry: Sorry — I'm limited to an allowlist of users. "
                "Ask my operator to add you to `AGENT_ALLOWED_USERS`."
            )
        return

    parsed = parse_input(strip_mentions(event.get("text", ""), deps.bot_user_id))

    if parsed.kind == "empty":
        await reply("Hi! Tell me what you need, or `!help` for what I can do.")
        return

    if parsed.kind == "meta":
        if parsed.meta == "help":
            await reply(help_text(deps.agent_def, config))
        elif parsed.meta == "new":
            # Take the conversation lock: clearing mid-turn would be undone
            # when the in-flight turn saves its session id at the end.
            if deps.locks.busy(key):
                _post_soon(client, channel, thread,
                           ":hourglass_flowing_sand: Finishing the current run first — "
                           "I'll forget this conversation right after.")
            async with deps.locks.hold(key):
                existed = await deps.store.clear(key)
            await reply(
                ":brain: Fresh session — I've forgotten this conversation."
                if existed else "Nothing to forget here yet — we're already fresh."
            )
        elif parsed.meta == "leave":
            async with deps.locks.hold(key):
                await deps.store.remove(key)
            is_dm = event.get("channel_type") == "im" or channel.startswith("D")
            await reply(
                "I've forgotten our conversation — and DMs always reach me, so just keep typing."
                if is_dm else
                ":wave: Left this thread and forgot its conversation. @mention me to bring me back."
            )
        elif parsed.meta == "status":
            uptime = int(time.time() - deps.started_at)
            gating = "off"
            if config.gated_tools:
                pats = ", ".join(f"`{p}`" for p in config.gated_tools)
                gating = f"{pats} — {len(deps.gates)} pending approval(s)"
            lines = [
                f"*{config.agent_name}* status",
                f"• engine: {engine_status(deps.agent_def, config)}",
            ]
            if deps.agent_def.engine.engine == "claude-code":
                lines.append(f"• permission mode: `{config.permission_mode}`")
            lines += [
                f"• approval gates: {gating}",
                f"• conversations: {len(deps.store)}",
                f"• uptime: {uptime // 3600}h {(uptime % 3600) // 60}m",
                f"• agent dir: `{config.agent_dir}`",
            ]
            await reply("\n".join(lines))
        return

    # ── an actual agent turn ──
    # Own the conversation from first real prompt (not for !help or a bare
    # mention — a stray "@agent !help" in a human thread must not capture it),
    # and BEFORE the turn runs, so replies during it queue instead of dropping.
    if explicit and not deps.store.owns(key):
        await deps.store.touch(key)

    if deps.locks.busy(key):
        _post_soon(client, channel, thread,
                   ":hourglass_flowing_sand: Still working on the previous message — "
                   "I'll take this one next.")

    async with deps.locks.hold(key):
        async with deps.semaphore:
            await _run_turn_to_slack(deps, client, event, key, parsed.prompt, thread)


async def _run_turn_to_slack(
    deps: Deps, client, event: dict, key: str, prompt: str, thread: str | None
) -> None:
    config = deps.config
    channel, ts = event["channel"], event["ts"]

    # Provenance trailer: appended (never prepended — a leading line would stop
    # "/command" prompts from being recognized as slash commands).
    prompt = f"{prompt}\n\n{format_slack_context(event.get('user'), channel)}"

    await _react(client, channel, ts, "eyes", add=True)
    status = StatusPoster(client, channel, thread)
    await status.start(":thought_balloon: _thinking…_")

    async def on_event(ev: TurnEvent) -> None:
        if ev.kind == "tool":
            detail = f" `{_snippet(ev.detail, 90)}`" if ev.detail else ""
            await status.update(f":wrench: {ev.tool}{detail}")
        elif ev.kind == "text":
            await status.update(f":speech_balloon: {_snippet(ev.text)}")

    tool_gate = None
    if config.gated_tools:
        gate = approvals.make_tool_gate(
            client=client, channel=channel, thread_ts=thread,
            requested_by=event.get("user"), registry=deps.gates, config=config,
            semaphore=deps.semaphore,
        )

        async def tool_gate(tool: str, tool_input: dict):
            # Pin the status line on the wait — the gate message says what's
            # pending, this says why nothing else is streaming.
            await status.update(f":raised_hand: waiting for approval — `{tool}`",
                                force=True)
            return await gate(tool, tool_input)

    async def run(resume_id: str | None) -> TurnResult:
        return await deps.turn_runner(
            prompt=prompt,
            config=config,
            agent_def=deps.agent_def,
            on_event=on_event,
            resume_session_id=resume_id,
            tool_gate=tool_gate,
        )

    resume_id = deps.store.get(key)
    result = await run(resume_id)

    # A resume of a purged/expired session dies BEFORE the SDK's init event —
    # so the failed result carries no session_id (the runner propagates one on
    # any post-init crash). Without recovery that bricks the conversation
    # forever; retry once from scratch. Pre-init death also means attempt 1 had
    # no side effects, so the retry can't double any work. Nothing is cleared
    # here: a successful retry overwrites the stored id below, and a failed one
    # leaves the conversation's memory intact.
    if not result.success and resume_id and result.session_id is None:
        log.warning("resume of session %s failed (%s); retrying fresh", resume_id, result.error)
        await status.update(":recycle: _previous session unavailable — starting fresh…_", force=True)
        result = await run(None)

    if result.session_id:
        await deps.store.set(key, result.session_id)

    await _react(client, channel, ts, "eyes", add=False)

    if not result.success:
        detail = result.error or "unknown error"
        text = result.text.strip()
        body = f":rotating_light: *Run failed:* {detail}"
        if text:
            body += f"\n{_snippet(text, 500)}"
        finalized = await status.finalize(body)
        if not finalized:
            await client.chat_postMessage(channel=channel, thread_ts=thread, text=body)
        await _react(client, channel, ts, "x", add=True)
        return

    chunks = chunk_message(md_to_mrkdwn(result.text)) or ["_(done — no text reply)_"]
    finalized = await status.finalize(chunks[0])
    rest = chunks[1:] if finalized else chunks
    for chunk in rest:
        await client.chat_postMessage(channel=channel, thread_ts=thread, text=chunk)

    if config.upload_artifacts and result.files_written:
        for path in uploadable_files(result.files_written, config.agent_dir):
            try:
                await client.files_upload_v2(
                    channel=channel, thread_ts=thread, file=str(path), title=path.name
                )
            except Exception:
                log.warning("artifact upload failed for %s", path, exc_info=True)

    await _react(client, channel, ts, "white_check_mark", add=True)
