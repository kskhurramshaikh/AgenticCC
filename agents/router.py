"""Smart model routing: picks the cheapest model that can do each agent turn well.

Before every turn a small, cheap model (ROUTER_MODEL, Haiku by default; well under $0.001 a call) reads the
new message and picks a tier:
  light    → MODEL_LIGHT    (Haiku)  acknowledgements, quick factual answers, status, short replies
  standard → MODEL_STANDARD (Sonnet) most work: discovery questions, normal docs, coding tasks, reviews
  deep     → MODEL_DEEP     (Opus)   high-stakes synthesis: PRD/ADR decisions, architecture, design
                                     directions, hard debugging, security, big reviews
The agent's own <KEY>_MODEL is its CEILING: routing never goes above it (Sonnet agents never use Opus).
Humans can force a tier by writing #deep / #opus, #standard / #sonnet or #light / #haiku in their message.
Scheduled jobs use standard. If the router fails, standard is used.
"""
import logging
import os
import re

import aiohttp

log = logging.getLogger("acc.router")

TIERS = ["light", "standard", "deep"]
_OVERRIDES = {"deep": r"#(deep|opus)\b", "standard": r"#(standard|sonnet)\b", "light": r"#(light|haiku)\b"}

ROUTER_PROMPT = """You route work for an AI agent team building an agentic call-center product. Pick the cheapest model tier that will do THIS turn well.

light: the agent only needs to acknowledge, give a short factual answer, report a status, or reply briefly. No new documents, no code, no multi-step work, no important judgment.
standard: the default for real work: asking or answering discovery questions, drafting or updating normal docs, routine coding, tests, CI/config, triage, summaries, normal reviews, planning tasks.
deep: only for high-stakes reasoning or synthesis where quality matters a lot: writing or finalizing a PRD, making architecture decisions or ADRs, creating design directions or a design system, complex multi-file debugging, security-sensitive work, reviewing a large change, resolving a conflict between agents, or when the human explicitly asks for the most careful work.

When unsure between two tiers, pick the lower one unless a mistake would be costly.
Agent: {agent} ({title})
Message the agent must handle:
<<<
{text}
>>>
Answer with JSON only: {{"tier": "light|standard|deep", "reason": "<8 words>"}}"""


def _tier_models() -> dict:
    return {"light": os.getenv("MODEL_LIGHT", "anthropic/claude-haiku-5.5"),
            "standard": os.getenv("MODEL_STANDARD", "anthropic/claude-sonnet-5.5"),
            "deep": os.getenv("MODEL_DEEP", "anthropic/claude-opus-5.5")}


def _rank(model: str) -> int:
    m = model.lower()
    return 2 if "opus" in m else 0 if "haiku" in m else 1


async def choose_model(agent_key: str, title: str, ceiling: str, text: str, scheduled: bool = False) -> tuple[str, str, str]:
    """Returns (model, tier, reason)."""
    models = _tier_models()
    if os.getenv("MODEL_ROUTING", "1") != "1":
        return ceiling, "fixed", "routing off"

    forced = next((t for t, rx in _OVERRIDES.items() if re.search(rx, text or "", re.I)), None)
    if forced:  # a human's explicit choice wins, even above the agent's ceiling
        return models[forced], forced, "requested in message"

    tier, reason = "standard", "default"
    if scheduled:
        reason = "scheduled job"
    else:
        key = os.getenv("OPENROUTER_API_KEY", "")
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post("https://openrouter.ai/api/v1/chat/completions",
                                  headers={"Authorization": f"Bearer {key}"},
                                  json={"model": os.getenv("ROUTER_MODEL", "anthropic/claude-haiku-5.5"),
                                        "max_tokens": 150, "temperature": 0, "reasoning": {"enabled": False},
                                        "messages": [{"role": "user", "content": ROUTER_PROMPT.format(
                                            agent=agent_key, title=title, text=(text or "")[-4000:])}]},
                                  timeout=aiohttp.ClientTimeout(total=12)) as r:
                    data = await r.json(content_type=None)
            raw = data["choices"][0]["message"]["content"] or ""
            m = re.search(r'"tier"\s*:\s*"(light|standard|deep)"', raw)
            if m:
                tier = m.group(1)
                r = re.search(r'"reason"\s*:\s*"([^"]*)', raw)
                reason = (r.group(1) if r else "")[:80]
            else:
                raise ValueError(f"no tier in router reply: {raw[:80]!r}")
        except Exception as e:
            log.warning("router failed (%s); using standard", e)
            reason = "router unavailable"

    # never above the agent's ceiling
    while _rank(models[tier]) > _rank(ceiling) and tier != "light":
        tier = TIERS[TIERS.index(tier) - 1]
    return models[tier], tier, reason


def short_name(model: str) -> str:
    m = model.lower()
    return "Opus" if "opus" in m else "Haiku" if "haiku" in m else "Sonnet" if "sonnet" in m else model.split("/")[-1]
