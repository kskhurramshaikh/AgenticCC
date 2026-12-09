"""Runs one agent turn (one Slack message) through the Claude Agent SDK, with per-role permissions."""
import logging
import os
import re
from pathlib import Path, PurePosixPath
from typing import Awaitable, Callable

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, ResultMessage
from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny

from config import AgentSpec

# Route all model calls through OpenRouter when a key is present (the SDK's Claude Code
# subprocess inherits these). ANTHROPIC_API_KEY must be empty or it takes precedence.
if os.getenv("OPENROUTER_API_KEY"):
    os.environ["ANTHROPIC_BASE_URL"] = "https://openrouter.ai/api"
    os.environ["ANTHROPIC_AUTH_TOKEN"] = os.environ["OPENROUTER_API_KEY"]
    os.environ["ANTHROPIC_API_KEY"] = ""

ROOT = Path(__file__).resolve().parent
PRODUCT_DIR = (ROOT.parent / "product").resolve()
PROMPTS = ROOT / "prompts"
TEAM_PROMPT = (PROMPTS / "team.md").read_text(encoding="utf-8")

# Read-only tools run without asking. Delegation happens in Slack (by @mention), not via
# hidden in-process sub-agents, so humans can see every handoff.
AUTO_TOOLS = ["Read", "Grep", "Glob", "WebSearch", "WebFetch", "TodoWrite"]
BLOCKED_TOOLS = ["Task", "Agent"]

# Shell commands that run without asking: read-only inspection and local tests.
SAFE_BASH = re.compile(
    r"^\s*(ls|dir|pwd|cat|head|tail|wc|tree|echo|which|"
    r"git (status|diff|log|show|branch|add|commit)|"
    r"python -m pytest|pytest|npm (test|run test|run lint)|npx (vitest|jest|eslint|tsc)|"
    r"ruff|mypy|node --version|python --version)\b"
)
SHELL_CHAINING = re.compile(r"[;&|`$<>]|\brm\b|\bsudo\b|\bcurl\b|\bwget\b")

# Owned areas. The architecture (ADRs, CLAUDE.md) only the Architect may change; product docs belong to
# Product (Documentor may write them too, as scribe). Everyone else must ask a human to write there.
DEVOPS_DIRS = {".github", "infra", "deploy", "docker", "k8s", "ops", "terraform", "helm"}
DEVOPS_FILES = {"Makefile", ".dockerignore", ".env.example", "Procfile", "render.yaml"}

Post = Callable[[str], Awaitable[None]]
Approve = Callable[[str, dict], Awaitable[tuple[bool, str]]]


def _product_rel(path: str) -> str | None:
    """Path relative to product/ (posix), or None if outside it."""
    try:
        p = Path(path)
        p = (PRODUCT_DIR / p).resolve() if not p.is_absolute() else p.resolve()
        return p.relative_to(PRODUCT_DIR).as_posix()
    except Exception:
        return None


def _is_architecture(rel: str) -> bool:
    return rel == "CLAUDE.md" or rel.startswith("docs/adr/")


def _is_test(rel: str) -> bool:
    p = PurePosixPath(rel)
    return ("tests" in p.parts or "test" in p.parts or "__tests__" in p.parts
            or re.match(r"^(test_.*|.*_test\..*|.*\.(test|spec)\..*|conftest\.py)$", p.name) is not None)


def _is_devops(rel: str) -> bool:
    p = PurePosixPath(rel)
    return (bool(p.parts) and p.parts[0] in DEVOPS_DIRS) or p.name in DEVOPS_FILES \
        or p.name.startswith(("Dockerfile", "docker-compose", "compose."))


def _is_root_github(path: str) -> bool:
    """GitHub only runs workflows from the repo root's .github/, which sits outside product/."""
    try:
        p = Path(path)
        p = (PRODUCT_DIR / p).resolve() if not p.is_absolute() else p.resolve()
        return p.relative_to(PRODUCT_DIR.parent / ".github") is not None
    except Exception:
        return False


def write_policy(role: str, path: str) -> str:
    """'allow' | 'ask' | 'deny' for a file write by this role."""
    if role == "devops" and _is_root_github(path):
        return "allow"  # CI workflows; still reach GitHub only through a human-approved push
    rel = _product_rel(path)
    if rel is None:
        return "ask"
    if _is_architecture(rel):
        return "allow" if role == "architect" else "deny"
    if role == "architect":
        return "allow" if rel.startswith("docs/architecture/") else "ask"
    if role == "product":
        return "allow" if rel.startswith("docs/product/") else "ask"
    if role == "documentor":
        return "allow" if rel.startswith("docs/") or rel == "README.md" else "ask"
    if role == "pm":
        return "allow" if rel.startswith("docs/pm/") else "ask"
    if role == "designer":
        return "allow" if rel.startswith("design/") else "ask"
    if rel.startswith("docs/"):
        return "ask"  # docs belong to product / documentor / pm / architect
    if role == "developer":
        return "allow"
    if role == "tester":
        return "allow" if _is_test(rel) else "ask"
    if role == "devops":
        return "allow" if _is_devops(rel) else "ask"
    return "ask"


def _make_gate(role: str, approve: Approve):
    async def gate(tool_name, input_data, context):
        if tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            path = input_data.get("file_path") or input_data.get("notebook_path", "")
            policy = write_policy(role, path)
            if policy == "allow":
                return PermissionResultAllow(updated_input=input_data)
            if policy == "deny":
                return PermissionResultDeny(
                    message="The architecture (docs/adr/, CLAUDE.md) is owned by ACC Architect. "
                            "Don't change it. @mention ACC Architect in the thread with your proposed change."
                )
        elif tool_name == "Bash":
            cmd = input_data.get("command", "")
            if SAFE_BASH.match(cmd) and not SHELL_CHAINING.search(cmd):
                return PermissionResultAllow(updated_input=input_data)

        approved, note = await approve(tool_name, input_data)
        if approved:
            return PermissionResultAllow(updated_input=input_data)
        return PermissionResultDeny(
            message=f"A human {note}. Don't retry this another way; ask in the thread how to proceed."
        )

    return gate


async def run_turn(spec: AgentSpec, prompt: str, resume: str | None, post: Post, approve: Approve,
                   mcp_servers: dict, mcp_tools: list[str], model: str | None = None) -> str | None:
    """Runs one agent on one prompt, posts its final answer, returns the session id."""
    PRODUCT_DIR.mkdir(parents=True, exist_ok=True)
    role_prompt = (PROMPTS / f"{spec.key}.md").read_text(encoding="utf-8")
    options = ClaudeAgentOptions(
        model=model or os.getenv(f"{spec.key.upper()}_MODEL", spec.default_model),
        cwd=str(PRODUCT_DIR),
        system_prompt={"type": "preset", "preset": "claude_code", "append": TEAM_PROMPT + "\n\n" + role_prompt},
        allowed_tools=AUTO_TOOLS + mcp_tools,
        disallowed_tools=BLOCKED_TOOLS,
        mcp_servers=mcp_servers,
        env={"GIT_AUTHOR_NAME": spec.name, "GIT_AUTHOR_EMAIL": f"{spec.key}@agenticcc.bot",
             "GIT_COMMITTER_NAME": spec.name, "GIT_COMMITTER_EMAIL": f"{spec.key}@agenticcc.bot"},
        can_use_tool=_make_gate(spec.key, approve),
        setting_sources=["project"],
        resume=resume,
        max_turns=int(os.getenv("MAX_TURNS", "80")),
    )

    session_id = resume
    async with ClaudeSDKClient(options=options) as client:
        await client.query(prompt)
        async for msg in client.receive_response():
            if isinstance(msg, ResultMessage):
                session_id = msg.session_id
                u = msg.usage or {}
                logging.getLogger("acc.usage").info(
                    "%s turn done: model=%s steps=%s in=%s cache_read=%s cache_write=%s out=%s",
                    spec.key, options.model, msg.num_turns, u.get("input_tokens"), u.get("cache_read_input_tokens"),
                    u.get("cache_creation_input_tokens"), u.get("output_tokens"))
                if msg.subtype == "success" and msg.result:
                    await post(msg.result)
                elif msg.subtype != "success":
                    await post(f":warning: Stopped ({msg.subtype}). @mention me in this thread to continue.")
    return session_id
