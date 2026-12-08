# AgenticCC: Agentic Call Center

A team of seven AI agents builds AgenticCC with humans in the **AgenticCC** Slack workspace. Each agent is its own Slack app that people and other agents can @mention. Code and docs live in [kskhurramshaikh/AgenticCC](https://github.com/kskhurramshaikh/AgenticCC).

| Agent | Role | Writes without asking | Tools |
|---|---|---|---|
| **ACC Product** | Product owner: vision, scope, PRD. Goes first, accepts features | `docs/product/` | web research, diagrams, GitHub read |
| **ACC Architect** | Lead architect: ADRs, reviews, blocks deviations | `docs/adr/`, `docs/architecture/`, `CLAUDE.md` | diagrams (C4/sequence/ER), Context7 docs, GitHub read + PR review, web research |
| **ACC PM** | Plan, issues, milestones, board, standups | `docs/pm/` | GitHub issues/milestones/labels, [AgenticCC Board](https://github.com/users/kskhurramshaikh/projects/1) (GitHub Projects), Google Sheets + AgenticCC calendar, Slack Lists + status canvas, Gantt diagrams |
| **ACC Documentor** | Records everything | `docs/` (not ADRs), `README.md` | auto-journal, daily doc run, diagrams, Slack overview canvas, GitHub read |
| **ACC Developer** | Implements to the architecture | code (not `docs/`) | `git_push` (human-approved), open/comment PRs, code search, Context7 docs |
| **ACC Tester** | Tests and verification | test files | Playwright headless browser (needs Node.js: `winget install OpenJS.NodeJS.LTS` then `npx -y playwright install chromium`), Context7 docs, PR read |
| **ACC DevOps** | CI/CD, containers, deployments | `.github/`, `infra/`, Dockerfiles, … | Context7 docs, GitHub read (Render + Actions once credentials are added) |

Every agent can read GitHub issues. Anything outside an agent's area, most shell commands, installs, deploys and pushes post **Approve / Deny** buttons for a human (`APPROVER_IDS`).

## Phases
1. **Discovery**: Product brainstorms with the humans → Documentor writes vision/PRD/personas in `docs/product/` → a human approves PRD v1.
2. **Architecture**: Product briefs Architect → Architect designs with the humans → ADRs.
3. **Kickoff briefing**: Product and Architect brief the team and humans on the full scope → PM creates milestones and issues.
4. **Build**: PM assigns → Developer/Tester/DevOps build → Architect reviews → Product accepts → Developer pushes (human-approved). Documentor records throughout.

## Documentation, automatically
- Every message in the acc-* channels is appended to `product/docs/journal/YYYY-MM-DD.md` (no model cost).
- Every evening (`DOC_RUN_TIME`, PST) ACC Documentor turns the day's journal and git changes into real docs and posts a summary in #acc-docs.
- ACC PM posts a weekday standup in #acc-briefs at `PM_STANDUP_TIME`.

## Local ⇄ GitHub sync (automatic)
While `app.py` runs, the local folder and GitHub are kept in sync every `GIT_SYNC_INTERVAL` seconds (default 5 min) and right after every agent turn:
1. Changes under `product/docs/` (journal, PRD, ADRs, meeting notes, …) are committed automatically as `docs: auto-sync`.
2. New commits on GitHub (merged PRs, web edits) are pulled with rebase; uncommitted local work is stashed and restored.
3. Docs-only commits are pushed automatically. Commits that touch code wait for a human **Approve** in #acc-dev (set `GIT_AUTO_PUSH_CODE=1` to skip).
4. On a conflict the pull is aborted (nothing lost) and #acc-dev gets an alert.

Changes to the agent runtime itself (`agents/`, outside `product/docs/`) count as code, so they are pushed after approval too.

## Security
- Slack and GitHub tokens stay in the Python process and are removed from the environment the agents' shells see.
- GitHub tokens are fine-grained and scoped to this repo only: Developer has Contents read/write, PM has Issues read/write.
- The repo is **public**: `.env`, `.venv/` and `agents/state/` are git-ignored. Never commit secrets.

## Run
```bash
cd agents
python -m venv .venv
.venv\Scripts\activate          # Windows  (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt
python app.py                   # starts every agent whose tokens are in .env
```

## Layout
```
slack/manifests/   one Slack app manifest per agent
agents/            runtime: app.py (Slack, routing, journal, schedules), agent_runner.py (SDK + permissions),
                   github_tools.py, slack_tools.py, approvals.py, config.py, prompts/
product/           the AgenticCC product: CLAUDE.md, docs/ (product, adr, architecture, pm, journal, ...), code
```
