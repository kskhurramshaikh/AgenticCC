#!/usr/bin/env bash
# Runs the agents from a git clone on the persistent disk, so their work (commits not yet pushed,
# thread state, Claude session history) survives restarts and redeploys.
set -euo pipefail
DATA="${DATA_DIR:-/var/data}"
REPO="$DATA/AgenticCC"
export HOME="$DATA/home"
mkdir -p "$HOME"
if [ ! -d "$REPO/.git" ]; then
  git clone "https://github.com/${GITHUB_REPO:-kskhurramshaikh/AgenticCC}.git" "$REPO"
fi
cd "$REPO"
git -c user.name="ACC Sync" -c user.email=sync@agenticcc.bot pull --rebase --autostash \
  || echo "git pull failed; starting from the copy on disk (git sync will retry)"
mkdir -p agents/state
cd agents
exec python3 app.py
