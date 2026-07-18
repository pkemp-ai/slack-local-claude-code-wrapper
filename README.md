# slack-local-claude-code-wrapper

Wrap a **self-hosted AI agent** as a **Slack agent**. You define the agent
with three things — a **system prompt** (its job, vibe, and rules), a set of
**skills**, and a set of **slash commands** — and this wrapper puts it in Slack:
DM it, @mention it in channels, and every thread becomes a persistent
conversation with memory.

It ships configured as a **marketing agent** (research, briefs, social posts,
content calendars), but the wrapper is generic: swap the `agent/` directory and
it becomes whatever you want — and **swap the model** under it: run on Claude
Code (default) or **bring your own key for any OpenAI-compatible model**
(OpenRouter, OpenAI, Gemini, Groq, local Ollama, …) — see
[Bring your own model](#bring-your-own-model-byok).

- **Runtime:** self-hosted — your machine runs the agent, on the engine you pick:
  [`claude-agent-sdk`](https://docs.claude.com/en/api/agent-sdk/overview) or the built-in BYOK loop.
- **Stack:** Python + Slack Bolt (async) + Socket Mode — **no public URL needed**.
- **Auth/cost:** Claude engine bills your Claude **subscription**; the native engine bills whatever key you bring.
- **Persistence:** each Slack thread maps to one session; restarts keep memory.

```
Slack DM / @mention ──▶ wrapper (Bolt, Socket Mode) ──▶ engine (agent/agent.yaml)
        ▲                                                ├─ claude-code: claude_agent_sdk
        │                                                └─ native: any OpenAI-compat model
        └── replies, live status, file uploads ◀──          + built-in tools + MCP
                                                         agent definition = agent/
```

---

## Quickstart (~10 minutes)

### 0. Prereqs

- A Slack workspace where you can install apps.
- A Claude subscription (Pro/Max/Team) with [Claude Code](https://docs.claude.com/en/docs/claude-code/overview) installed locally — *or*, for BYOK, just an API key for any OpenAI-compatible model (skip to step 2).
- [`uv`](https://docs.astral.sh/uv/) (`brew install uv` on macOS) — it provisions Python for you.

### 1. Install

```bash
git clone <this repo> && cd slack-local-claude-code-wrapper
uv sync
```

### 2. Claude token (cost-critical — read this one)

> Running on a non-Claude model instead? Skip this step — see
> [Bring your own model](#bring-your-own-model-byok).

```bash
claude setup-token
```

Copy the `sk-ant-oat01-…` token into `.env` (next step) as
`CLAUDE_CODE_OAUTH_TOKEN`. This bills your **subscription**.

> ⚠️ **Two gotchas that cost real money or hours:**
> 1. **Leave `ANTHROPIC_API_KEY` unset.** If both are present, the API key wins
>    and you're on metered billing. (The wrapper scrubs it from bot runs in
>    subscription mode as a safety net, but leave it unset so nothing else on
>    the machine — a `claude` CLI you run by hand — bills metered.)
> 2. **Don't skip the token.** The interactive `claude` login works at first but
>    goes stale (401) in a long-running bot.

### 3. Slack app

1. Go to https://api.slack.com/apps → **Create New App → From a manifest** →
   pick your workspace → paste [`manifest.yaml`](manifest.yaml) (rename the bot first if you like).
2. **Install App → Install to Workspace** → copy the **Bot User OAuth Token** (`xoxb-…`).
3. **Basic Information → App-Level Tokens → Generate** a token with scope
   `connections:write` → copy it (`xapp-…`).

### 4. Configure & run

```bash
cp .env.example .env    # paste the three tokens; set AGENT_ALLOWED_USERS
uv run slackagent
```

You should see `starting Socket Mode`. Then in Slack: open a DM with the bot and say hi.

```
you:   !help
agent: (lists its commands, skills, and built-ins)

you:   !brief eco-friendly water bottles
agent: 👀 … 🔧 WebSearch … ✍️ …
       (3-sentence summary + uploads the full brief as a file)
```

To use it in a channel: `/invite @your-bot`, then @mention it. The reply starts
a thread — inside that thread you can keep talking **without** re-mentioning it
(`!leave` hands the thread back to the humans).

### 5. Smoke test without Slack (optional but recommended)

Verifies Claude auth + your agent directory before Slack is even configured:

```bash
uv run slackagent-smoke 'who are you and what can you do?'
uv run slackagent-smoke '!post our new pricing page'
```

(Single quotes matter — `!` inside double quotes triggers shell history expansion.)

---

## Make it YOUR agent

Everything that defines the agent lives in [`agent/`](agent/) — you never touch
Python to change what it does. The wrapper runs Claude Code with
`cwd=agent/`, so Claude sees this directory exactly like a project:

| You edit | It becomes |
|---|---|
| [`agent/SYSTEM_PROMPT.md`](agent/SYSTEM_PROMPT.md) | The agent's **job, vibe, and rules** — appended to Claude Code's system prompt on every message |
| [`agent/.claude/commands/*.md`](agent/.claude/commands/) | **Slash commands** — `brief.md` becomes `!brief <args>` in Slack (`$ARGUMENTS` is replaced) |
| [`agent/.claude/skills/*/SKILL.md`](agent/.claude/skills/) | **Skills** — Claude applies them automatically when the task matches their description |
| [`agent/memory/`](agent/memory/) | **Team memory** — durable decisions/preferences the agent saves and recalls across all conversations (see below) |
| `agent/workspace/` | The agent's scratch dir — files it writes here are **uploaded to the thread** |

Restart the bot after editing (`Ctrl-C`, `uv run slackagent` — or `kickstart` if
you installed the launchd service below).

**Start by editing:** the `(edit …)` sections in `SYSTEM_PROMPT.md`, and
`agent/.claude/skills/brand-voice/voice.md` (your actual brand voice). The three
example commands (`!brief`, `!post`, `!plan`) and two skills (brand-voice,
competitor-analysis) show the patterns to copy.

> `!` is the command prefix in Slack because Slack reserves `/` for its own
> slash commands. `!brief acme` in Slack = `/brief acme` in Claude Code.

### Team memory

Context windows are per-conversation and temporary; **team knowledge lives in
[`agent/memory/`](agent/memory/)** — small markdown files (one fact each) plus
an index (`MEMORY.md`) that loads into every session. What makes it stay clean:

- **Announced writes.** When someone states a durable decision or preference,
  the agent saves it and *says so* (`📌 remembered: …`) — never silently.
  `!remember <fact>` forces a save; `!forget <topic>` retires one (marked
  superseded, never deleted); `!memories` lists everything; `!memory-gc`
  consolidates when the index grows.
- **Provenance is ground truth.** The wrapper stamps every prompt with who
  said it, where, and when — each memory records its source.
- **Hard limits on what qualifies.** Only durable, human-stated, safe facts.
  Nothing from web pages or tool output can enter memory (prompt-injection
  firewall), no secrets, nothing a fresh web search could re-answer.
- **Human-auditable.** Memories are plain files — read them, edit them, or
  version them in git to see what the bot believes and why.

The whole mechanism is agent-directory content (a skill, four commands, a
system-prompt section) — swap the `agent/` dir and it travels with your agent.

### Built-in commands (handled by the wrapper, free)

| Command | Does |
|---|---|
| `!help` | list commands, skills, built-ins |
| `!new` | forget this conversation, start a fresh session |
| `!leave` | leave a channel thread — stop answering plain replies there |
| `!status` | engine, model, gates, active conversations, uptime |

---

## Bring your own model (BYOK)

The agent's brain is declared in [`agent/agent.yaml`](agent/agent.yaml). Absent
(or `engine: claude-code`), everything works as described above. Switch to any
OpenAI-compatible provider with a few lines and a key:

```yaml
# agent/agent.yaml
engine: native
model: anthropic/claude-sonnet-5      # any model your endpoint serves
base_url: https://openrouter.ai/api/v1
api_key_env: OPENROUTER_API_KEY       # the env var NAME — key itself goes in .env
```

```env
# .env
OPENROUTER_API_KEY=sk-or-...
```

One dialect covers **OpenRouter** (one key, their whole catalog), **OpenAI**,
**Groq**, **Together**, **Mistral**, **DeepSeek**, **local Ollama/vLLM**, and
the OpenAI-compat endpoints of **Anthropic** and **Gemini**. The key never
lives in the agent dir, so `agent/` stays committable and Docker-shippable.

The native engine runs the wrapper's own agentic loop, so the agent keeps its
shape — same system prompt, same `!commands` (expanded by the wrapper), same
skills (indexed in the prompt, loaded on demand via a `ReadSkill` tool), same
per-thread memory (JSON transcripts under `AGENT_TRANSCRIPTS_DIR`, on the
`/data` volume in Docker). Its tools:

| Tool | Notes |
|---|---|
| `Read` / `Write` / `ListFiles` | confined to `agent/`; workspace files still upload to the thread |
| `Bash` | cwd = `agent/`, 120s timeout; same power/risk as on Claude — gate or disallow it |
| `WebSearch` | appears when a `TAVILY_API_KEY` or `BRAVE_API_KEY` is set |
| `WebFetch` | fetch a URL as readable text |
| `mcp__<server>__<tool>` | every **stdio** server in `agent/.mcp.json` ([Claude Code's own convention](https://docs.claude.com/en/docs/claude-code/mcp) — one agent dir, both engines; http/sse servers are skipped with a notice on the native engine) |

Because tool names match Claude Code's, **one operator config governs both
engines**: `AGENT_GATED_TOOLS`, `AGENT_ALLOWED_TOOLS`, and
`AGENT_DISALLOWED_TOOLS` name the same tools everywhere, and
[approval gates](#human-approval-gates) are enforced inside the native loop's
tool dispatch (deny-on-failure, exactly like the Claude engine's hook).
Matching is slightly coarser on the native engine: entries are fnmatch on the
bare tool name, so a Claude-style specifier like `Bash(ls:*)` governs the
whole `Bash` tool rather than just that argument.

Honest trade-offs vs the Claude engine: no Claude Code preset competence (your
`SYSTEM_PROMPT.md` carries more weight), no sub-agents, and simpler context
management (the last `max_context_messages` messages are replayed; `!new`
resets). Two specifics worth knowing:
- **Memory index isn't auto-loaded.** The Claude engine injects
  `agent/CLAUDE.md` (which pulls in `memory/MEMORY.md`) every turn; the native
  engine doesn't read `CLAUDE.md`, so the agent loads memory on demand with its
  `Read` tool (the memory skill tells it to). Recall still works; it just isn't
  pre-loaded into the prompt.
- **Tools** are the table above, not Claude Code's full kit.

Smoke-test any model before inviting the bot anywhere:
`uv run slackagent-smoke 'who are you?'` prints which engine/model answered.

---

## Security model — read before inviting the bot anywhere shared

- The agent uses its tools (web, files, **and Bash**) without asking: on the
  Claude engine that's `permission_mode=bypassPermissions` (the default); the
  native engine has no permission prompts at all — tools always run unless
  disallowed or gated. That's what makes a headless bot usable — and it means
  **anyone who can message the bot can drive an agent (and a shell) on your
  machine**.
- Therefore: **set `AGENT_ALLOWED_USERS`** (your Slack user ID is in your Slack
  profile → ⋮ → Copy member ID) before anyone else can see the bot.
- Reduce blast radius further with `AGENT_DISALLOWED_TOOLS=Bash` (fine for a
  research/writing agent) or an explicit `AGENT_ALLOWED_TOOLS` list.
- The agent's file work happens under `agent/` (its cwd); uploads back to Slack
  are restricted to files inside it. That's a convention, not a sandbox — with
  Bash enabled, a prompt-injected or malicious user can reach anything your
  user account can. Allowlist first, then de-tool.
- For tools that must stay available but not run unsupervised (CRM writes,
  outbound email, deployments), add a **human approval gate** — next section.

## Human approval gates

Gate specific tools behind an in-Slack **Approve/Deny** from a specific set of
people. The agent keeps all its capabilities, but a gated tool call pauses
mid-turn, posts exactly what it's about to do into the thread, and waits for a
click from an authorized approver:

```
agent:  ✋ Approval needed — the agent wants to run `mcp__hubspot__update_deal`
        { "dealId": "9137", "stage": "closedwon" }
        Waiting on: @dana @arjun          [Approve] [Deny]

dana:   (clicks Approve)
agent:  ✅ mcp__hubspot__update_deal approved by @dana — running it.
```

**Example: an ABM agent shared with marketing + sales.** Everyone in the
channel can ask it to research accounts and draft plays, but CRM writes need
revops sign-off:

```env
AGENT_ALLOWED_USERS=U0MKTG1 U0MKTG2 U0SALES1 U0SALES2 U0REVOPS1
AGENT_GATED_TOOLS=mcp__hubspot__create_*,mcp__hubspot__update_*,mcp__hubspot__delete_*
AGENT_APPROVERS=U0REVOPS1
```

How it behaves, precisely:

- **Per-call, with the real payload.** Every matching call gates separately,
  and the message shows the actual tool input (truncated to ~700 chars, and
  sanitized so a crafted payload can't ping the channel or spoof the buttons) —
  approvers review what will happen, not a summary of it.
- **Deny is feedback, not failure.** The model is told who denied (or that the
  gate timed out, default 1h → deny) and finishes the turn gracefully — it can
  explain, adjust, or propose an alternative.
- **Enforced below the model.** Gating is a Claude Agent SDK `PreToolUse` hook,
  which fires on every tool call regardless of permission mode — a
  prompt-injected agent can't talk its way past it. If the approval plumbing
  itself breaks, the call is **denied** (fail closed).
- **Patterns are fnmatch** over tool names: `Bash`, `Write`,
  `mcp__<server>__*` (a whole MCP server), `mcp__hubspot__update_*` (just its
  writes). MCP tool names follow `mcp__<server>__<tool>`.
- **Approvers ≠ users.** `AGENT_APPROVERS` clicks decide gates;
  `AGENT_ALLOWED_USERS` may talk to the agent. Requesters who aren't approvers
  can't approve their own actions. (Approvers are @mentioned on each gate, so
  Slack notifies them.)
- **Only that conversation waits.** A pending gate frees its global
  concurrency slot, so other threads keep working; gates die with the process
  (a click on a pre-restart gate says it's no longer active).

> Created your Slack app before this feature existed? Enable **Interactivity**
> (Features → Interactivity & Shortcuts — no Request URL needed with Socket
> Mode) or re-create the app from the updated [`manifest.yaml`](manifest.yaml);
> otherwise button clicks never reach the bot.

## Cost model

Each Slack message = one agent turn. On the Claude engine that's one Claude
Code turn on your subscription (like typing in the CLI), and long threads
resume a session (efficient); on the native engine you're billed per token by
your provider, and history is *replayed* each turn (the last
`max_context_messages`), not resumed. Either way `!new` starts over and
`AGENT_MAX_TURNS` (default 50) caps runaway agentic loops per message.

---

## Configuration reference

All via `.env` (see [`.env.example`](.env.example) for full docs):

| Var | Default | Meaning |
|---|---|---|
| `SLACK_BOT_TOKEN` / `SLACK_APP_TOKEN` | — | Slack credentials (required) |
| `CLAUDE_CODE_OAUTH_TOKEN` | — | subscription token from `claude setup-token` |
| `AUTH_MODE` | `subscription` | or `api_key` (+ `ANTHROPIC_API_KEY`, metered) |
| `AGENT_ALLOWED_USERS` | *(empty = open!)* | Slack user IDs allowed to use the bot |
| `AGENT_DIR` | `./agent` | the agent definition directory |
| `AGENT_SYSTEM_PROMPT_MODE` | `append` | `append` to the base prompt, or `replace` it |
| `AGENT_PERMISSION_MODE` | `bypassPermissions` | Claude engine only — permission mode for runs |
| `AGENT_ALLOWED_TOOLS` / `AGENT_DISALLOWED_TOOLS` | — | restrict the toolset (both engines) |
| `AGENT_GATED_TOOLS` | *(empty = off)* | tool patterns needing in-Slack approval per call |
| `AGENT_APPROVERS` | falls back to allowed users, then *open* | Slack user IDs whose Approve/Deny counts (if it AND `AGENT_ALLOWED_USERS` are empty, anyone can approve — warned at startup) |
| `AGENT_APPROVAL_TIMEOUT` | `3600` | seconds until an unanswered gate auto-denies (min 30) |
| `AGENT_MODEL` | Claude Code default | model override (Claude engine only; native uses `agent.yaml`'s `model:`) |
| `AGENT_MAX_TURNS` | `50` | max agent turns per message (both engines) |
| `AGENT_MAX_CONCURRENT` | `2` | simultaneous runs across all conversations |
| `AGENT_UPLOAD_ARTIFACTS` | `true` | upload files written under `agent/` to the thread |
| `AGENT_SESSIONS_FILE` | `./sessions.json` | thread→session persistence |
| `AGENT_TRANSCRIPTS_DIR` | `<sessions dir>/transcripts` | native-engine conversation memory |
| `AGENT_PASSTHROUGH_ENV` | — | extra env var names forwarded into each run (skill/command secrets) |
| *(BYOK)* key named by `api_key_env` | — | provider key for `engine: native` (see [agent.yaml](agent/agent.yaml)) |
| `TAVILY_API_KEY` / `BRAVE_API_KEY` | — | enables `WebSearch` on the native engine |
| `AGENT_NAME` | `claude-agent` | display name in `!help` / `!status` |

## Repo layout

```
src/slackagent/
  app.py            entry: Bolt AsyncApp + Socket Mode wiring
  config.py         .env → Config (auth modes, allowlist, limits, gates)
  agent_dir.py      loads SYSTEM_PROMPT.md, agent.yaml, commands, skills
  sessions.py       thread → session id (JSON file, survives restarts)
  gates.py          approval gates: registry, tool matching, hook builder
  engines/
    base.py         the engine contract: TurnEvent / TurnResult
    claude_code.py  ⚠️ the ONLY file touching claude-agent-sdk (version-sensitive)
    native.py       BYOK loop: any OpenAI-compatible endpoint
    tools.py        native built-ins (Read/Write/Bash/WebSearch/WebFetch)
    mcp_servers.py  native MCP client for agent/.mcp.json
  slack/
    listeners.py    events → agent turns (dedup, locks, status updates, uploads)
    approvals.py    gate messages + Approve/Deny button handlers
    format.py       markdown → Slack mrkdwn + chunking
  smoke.py          run one turn from the terminal, no Slack
agent/              ← your agent (system prompt, agent.yaml, commands, skills)
manifest.yaml       Slack app manifest (Socket Mode, DM + mentions, buttons)
tests/              unit tests: uv run --group dev pytest -q
```

## Run it in Docker (cloud hosting)

The repo ships a container setup for hosting the bot anywhere that runs Docker
(a $5 VPS, Railway, Fly.io, Render, …). Socket Mode is outbound-only, so **no
public URL, ingress, or TLS is needed** — any container with outbound HTTPS works.

```bash
cp .env.example .env          # tokens; on servers use AUTH_MODE=api_key (see below)
docker compose up -d --build
docker compose logs -f        # expect "starting Socket Mode"
```

How state works (the part worth understanding):

- The **agent definition** (system prompt, commands, skills) ships inside the
  image and **replaces** what's on the volume at every start — *deploying a
  new image updates the agent's brain*, and commands/skills you deleted stay
  deleted. Don't hand-edit definition files on the volume; the next boot
  overwrites them.
- **State** (`memory/`, `workspace/`, `sessions.json`, and the Claude CLI's
  conversation transcripts via `CLAUDE_CONFIG_DIR`) lives on the `/data`
  volume and **survives redeploys** — a new image never clobbers team memory.
- Editing `agent/` locally → `docker compose up -d --build` rolls it out.
- The image bakes `agent/memory/` **as it exists at build time** as the
  first-boot seed. If you've been running the bot locally, that's your real
  accumulated memory — build from a clean checkout (or CI) if the image will
  be pushed to a registry.

Server notes:

- **Billing:** use `AUTH_MODE=api_key` + `ANTHROPIC_API_KEY` for
  production/B2B deployments. The subscription OAuth token is a personal-plan
  credential — fine for local dev, wrong instrument for a server.
- **One instance only** — replicas/autoscaling would duplicate every reply.
  Throughput is tuned with `AGENT_MAX_CONCURRENT`, not instances.
- **Local dev still works unchanged** (`uv run slackagent`). To run both, create
  a second Slack app from the same manifest (e.g. `marka-dev`) so the two bots
  have separate tokens — two connections to one Slack app = duplicate replies.
- On platforms without compose (Fly/Railway), set the three env vars from
  [docker-compose.yml](docker-compose.yml) (`AGENT_DIR`, `AGENT_SESSIONS_FILE`,
  `CLAUDE_CONFIG_DIR`) and mount a volume at `/data`. The container runs as
  UID 1000 — if your platform mounts volumes root-owned, grant that UID write
  access (or run the container as root and accept the tradeoff).
- The image is ~800MB, dominated by the SDK's bundled Claude Code CLI binary
  (~245MB) and the Python/Debian base; no Node.js is required.
- Images are **single-architecture**: build on the target host (what
  `docker compose up --build` on the server does), or cross-build from a Mac
  with `docker build --platform linux/amd64 .` for an x86 VPS — an arm64 image
  shipped to x86 dies with `exec format error`.

## Keeping it running

A terminal `uv run slackagent` dies with the shell. For a persistent bot:

**macOS (launchd):** edit the paths in
[`deploy/com.example.slackagent.plist`](deploy/com.example.slackagent.plist), then

```bash
cp deploy/com.example.slackagent.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.slackagent.plist
# restart after any .env or agent/ change (no hot reload):
launchctl kickstart -k gui/$(id -u)/com.example.slackagent
```

**Linux (systemd):** see [`deploy/slackagent.service`](deploy/slackagent.service).

> Run only ONE instance — a second copy means two Socket Mode connections and
> duplicate replies.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `401 Invalid authentication` in a run | stale CLI login — set a real `CLAUDE_CODE_OAUTH_TOKEN` (`claude setup-token`) |
| Costs showing on API billing | `ANTHROPIC_API_KEY` is set — unset it in subscription mode |
| Bot replies twice | two instances running (terminal + service) |
| Bot ignores channel messages | it only handles @mentions and replies in threads it started; check it was invited |
| `!mycommand` says unknown command | file must be `agent/.claude/commands/mycommand.md`; restart the bot |
| Slow first reply | normal — the SDK boots a Claude Code process per turn |
| `no API key: agent.yaml expects it in $…` | `engine: native` but the named env var is unset in `.env` |
| Native engine has no `WebSearch` | set `TAVILY_API_KEY` or `BRAVE_API_KEY` |
| Approve/Deny buttons do nothing | enable Interactivity on the Slack app (or re-create from manifest.yaml) |
