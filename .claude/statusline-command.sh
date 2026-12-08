#!/bin/bash

input=$(cat)

# Workspace
cwd=$(jq -r '.workspace.current_dir // .cwd // empty' <<< "$input")
[ -z "$cwd" ] && cwd=$(pwd)

# Existing status line
printf '\033[01;32m%s@%s\033[00m:\033[01;34m%s\033[00m' \
    "$(whoami)" "$(hostname -s)" "$cwd"

# Cache information
session=$(jq -r '.session_id // empty' <<< "$input")
expires=$(jq -r '.prompt_cache.expires_at // empty' <<< "$input")
ttl=$(jq -r '.prompt_cache.ttl // empty' <<< "$input")

# Notification thresholds (seconds)
WARN_1H=300
WARN_5M=60

# Skip if cache information is unavailable
[[ "$expires" =~ ^[0-9]+$ ]] || exit 0
[ -n "$session" ] || exit 0

now=$(date +%s)
remaining=$((expires - now))

if [ "$ttl" = "5m" ]; then
    threshold=$WARN_5M
else
    threshold=$WARN_1H
fi

# Per-session notification state
state_dir="${XDG_RUNTIME_DIR:-/tmp}/claude-cache-$(id -u)"
mkdir -p -m 700 "$state_dir"

# Display cache state
if (( remaining <= 0 )); then
    printf ' | \033[31mCache: COLD\033[0m'
    exit 0
fi

minutes=$((remaining / 60))
seconds=$((remaining % 60))

if (( remaining <= threshold )); then
    printf ' | \033[33mCache: %02d:%02d\033[0m' \
        "$minutes" "$seconds"

    # Notify only once per session and expiration
    if mkdir "$state_dir/$session-$expires" 2>/dev/null; then
        (
            cd "$cwd" || exit 0
            bash "$HOME/.claude/hooks/notify.sh" \
                "Prompt cache expires in ${minutes}m ${seconds}s"
        ) </dev/null >/dev/null 2>&1 &
    fi
else
    printf ' | \033[32mCache: %02d:%02d\033[0m' \
        "$minutes" "$seconds"
fi
