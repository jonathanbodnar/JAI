"""Role → model resolution. Roles are stable; slugs swap via env."""

from __future__ import annotations

from enum import StrEnum

from langchain_openai import ChatOpenAI

from ..config import Settings, get_settings
from .openrouter import openrouter_chat


class Role(StrEnum):
    ORCHESTRATOR = "orchestrator"
    RESPOND = "respond"
    REFLECTION = "reflection"
    STRATEGY = "strategy"
    SKILL_BUILDER = "skill_builder"
    FAST = "fast"


# Slugs OpenRouter has retired, mapped to their current replacement.
# This self-heals stale values coming from Railway env overrides we
# can't edit directly — a dead slug 404s the whole turn otherwise
# ("No endpoints found for google/gemini-2.0-flash-001").
_DEAD_MODEL_REMAP: dict[str, str] = {
    "google/gemini-2.0-flash-001": "google/gemini-2.5-flash",
    "google/gemini-2.0-flash": "google/gemini-2.5-flash",
    "google/gemini-flash-1.5": "google/gemini-2.5-flash",
}


def model_for(role: Role, *, settings: Settings | None = None) -> str:
    s = settings or get_settings()
    slug = {
        Role.ORCHESTRATOR: s.jai_model_orchestrator,
        Role.RESPOND: s.jai_model_respond,
        Role.REFLECTION: s.jai_model_reflection,
        Role.STRATEGY: s.jai_model_strategy,
        Role.SKILL_BUILDER: s.jai_model_skill_builder,
        Role.FAST: s.jai_model_fast,
    }[role]
    return _DEAD_MODEL_REMAP.get(slug, slug)


def chat_for(
    role: Role,
    *,
    temperature: float = 0.3,
    max_tokens: int | None = None,
    streaming: bool = True,
    settings: Settings | None = None,
) -> ChatOpenAI:
    return openrouter_chat(
        model_for(role, settings=settings),
        temperature=temperature,
        max_tokens=max_tokens,
        streaming=streaming,
        settings=settings,
    )
