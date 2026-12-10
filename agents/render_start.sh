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
# Restore small state files (GitHub board IDs, Google folder/calendar IDs) from env if missing on the disk.
python3 - <<'PY'
import os, json, pathlib
for env, name in (("ACC_STATE_PM_PROJECT", "pm_project.json"), ("ACC_STATE_GOOGLE", "google.json")):
    p = pathlib.Path("agents/state") / name
    if os.getenv(env) and not p.exists():
        p.write_text(json.dumps(json.loads(os.environ[env]), indent=2))
        print(f"restored agents/state/{name}")
PY
cd agents
exec python3 app.py
