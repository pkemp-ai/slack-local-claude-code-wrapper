#!/bin/sh
# Container entrypoint: reconcile the baked-in agent definition with the
# persistent volume, then exec the real command under tini (PID 1).
#
# The split that makes deploys safe:
#   - DEFINITION (SYSTEM_PROMPT.md, .claude/, CLAUDE.md, ...) ships with the
#     image and REPLACES what's in AGENT_DIR on every start — deploying a new
#     image updates the agent's brain, and files you deleted from agent/ stay
#     deleted. Don't hand-edit definition files on the volume: the next boot
#     overwrites them.
#   - STATE (memory/, workspace/) belongs to the volume — memory is seeded
#     once from the image and NEVER touched afterwards; a redeploy must not
#     clobber what the team taught the bot.
set -eu

SEED=/app/agent

if [ -n "${AGENT_DIR:-}" ]; then
    mkdir -p "$AGENT_DIR"
    # Canonicalize before the self-copy guard: a trailing slash, doubled
    # slashes, or a symlinked spelling of the seed path must not sneak past
    # the string compare and make the sync copy the seed onto itself.
    TARGET=$(realpath "$AGENT_DIR")

    if [ "$TARGET" != "$(realpath "$SEED")" ]; then
        # 1. Remove the previous definition — everything except state — so
        #    the image is authoritative and deletions propagate.
        for entry in "$TARGET"/* "$TARGET"/.[!.]* "$TARGET"/..?*; do
            [ -e "$entry" ] || [ -L "$entry" ] || continue
            case "$(basename "$entry")" in memory|workspace) continue ;; esac
            rm -rf "$entry"
        done

        # 2. Copy in the new definition. tar (not a find|read loop) so any
        #    filename — spaces, newlines — and empty dirs/modes survive.
        tar -C "$SEED" --exclude='./memory' --exclude='./workspace' -cf - . \
            | tar -C "$TARGET" -xf -

        # 3. Seed state only if absent, and atomically: a container killed
        #    mid-copy must not leave a half-seeded memory/ that the guard
        #    would then treat as present forever.
        if [ -d "$SEED/memory" ] && [ ! -e "$TARGET/memory" ]; then
            rm -rf "$TARGET/.memory.seed.tmp"
            cp -r "$SEED/memory" "$TARGET/.memory.seed.tmp"
            mv "$TARGET/.memory.seed.tmp" "$TARGET/memory"
        fi
        mkdir -p "$TARGET/workspace"
    fi
fi

# Claude Code keeps session transcripts under its config dir; without this on
# the volume, conversations lose their memory on every redeploy (the wrapper
# recovers via its stale-resume retry, but context is gone). Compose sets
# CLAUDE_CONFIG_DIR=/data/.claude; we just make sure it exists.
if [ -n "${CLAUDE_CONFIG_DIR:-}" ]; then
    mkdir -p "$CLAUDE_CONFIG_DIR"
fi

exec "$@"
