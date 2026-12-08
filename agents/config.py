"""The AgenticCC agent team. Each agent is its own Slack app (own name, tokens, @mention)."""
from dataclasses import dataclass


@dataclass(frozen=True)
class AgentSpec:
    key: str            # env prefix + prompt file name: PRODUCT_SLACK_BOT_TOKEN, prompts/product.md
    name: str           # Slack display name
    title: str          # one-line role, shown to every agent in the team roster
    default_model: str  # overridden by <KEY>_MODEL in .env


OPUS = "anthropic/claude-opus-5.5"
SONNET = "anthropic/claude-sonnet-5.5"

SPECS = [
    AgentSpec("product", "ACC Product",
              "product owner; owns the product vision, scope and requirements (PRD); goes first", OPUS),
    AgentSpec("architect", "ACC Architect",
              "lead architect; owns the agreed architecture (ADRs, CLAUDE.md), assigns and reviews technical work", OPUS),
    AgentSpec("designer", "ACC Designer",
              "UI/UX and conversation designer; owns the screens, design system and how the AI agents talk", OPUS),
    AgentSpec("pm", "ACC PM",
              "project manager; owns the plan, GitHub issues/milestones, Slack board, status and risks", SONNET),
    AgentSpec("documentor", "ACC Documentor",
              "records everything: product docs, decisions, meeting notes, changelog, runbooks; daily doc run", SONNET),
    AgentSpec("developer", "ACC Developer",
              "implements features exactly to the agreed architecture; only agent that pushes to GitHub", SONNET),
    AgentSpec("tester", "ACC Tester",
              "writes and runs tests, verifies acceptance criteria, reports evidence", SONNET),
    AgentSpec("devops", "ACC DevOps",
              "CI/CD, containers, environments and deployments", SONNET),
]

SPECS_BY_KEY = {s.key: s for s in SPECS}
