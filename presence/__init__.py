"""presence — voice, message types, diary, work files, initiative triggers, action policy for the Nerveseed host.

Design: lab note presence_design_v1. Standard library only. No network, no LLM call of its own:
the host passes its tools-off completion as `llm=callable(system, user) -> str`.
"""
from .messages import (compose, build_prompt, parse_draft, fallback, link_sources, anticipation_line, Delivery, TYPES,
                       DETERMINISTIC, PROMPT_VERSION, RELAY_PURPOSE, MAX_TOKENS)
from .diary import Diary, diary_entry, render_agenda, entries_from_log
from . import artifacts, replies, policy, triggers, voice

__all__ = ["compose", "build_prompt", "parse_draft", "fallback", "link_sources", "anticipation_line", "Delivery",
           "TYPES", "DETERMINISTIC", "PROMPT_VERSION", "RELAY_PURPOSE", "MAX_TOKENS", "Diary", "diary_entry",
           "render_agenda", "entries_from_log", "artifacts", "replies", "policy", "triggers", "voice"]
