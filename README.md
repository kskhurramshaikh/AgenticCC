# AgenticCC: Agentic Call Center

A team of seven AI agents builds AgenticCC with humans in the **AgenticCC** Slack workspace. Each agent is its own Slack app that people and other agents can @mention. Code and docs live in [kskhurramshaikh/AgenticCC](https://github.com/kskhurramshaikh/AgenticCC).

| Agent | Role | Writes without asking | Extra tools |
|---|---|---|---|
| **ACC Product** | Product owner: vision, scope, PRD. Goes first, accepts features | `docs/product/` | |
| **ACC Architect** | Lead architect: ADRs, reviews, blocks deviations | `docs/adr/`, `docs/architecture/`, `CLAUDE.md` (only one allowed on ADRs/CLAUDE.md) | |
| **ACC PM** | Plan, GitHub issues/milestones, Slack board, standups | `docs/pm/` | GitHub issues and milestones (write), Slack Lists |
| **ACC Documentor** | Records everything: product docs, decisions, meetings, changelog, runbooks | `docs/` (not ADRs), `README.md` | Auto-journal of all acc-* messages |
| **ACC Developer** | Implements to the architecture | code (not `docs/`) | `git_push` (only pusher, human-approved) |
| **ACC Tester** | Tests and verification | test files | |
| **ACC DevOps** | CI/CD, containers, deployments | `.github/`, `infra/`, Dockerfiles, … | |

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
