# AgenticCC: Agentic Call Center

This is the product repo the ACC Architect and its sub-agents build in.

## Status
Day 0. Scope, stack and architecture are not decided yet. The Architect proposes them in Slack (#acc-dev), and humans approve before anything is built.

## Conventions (update as decisions land)
- Decisions are recorded as ADRs in `docs/adr/NNNN-kebab-title.md`.
- Secrets never go in files; use env vars and keep `.env.example` current.
- Every feature ships with tests, and the tester sub-agent verifies them before it's reported done.
