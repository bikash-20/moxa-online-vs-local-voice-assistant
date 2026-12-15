"""Skill source resolvers — Hermes, OpenClaw, generic GitHub."""

from moxa_persona.skills.sources.base import ResolvedSkill, SourceResolver
from moxa_persona.skills.sources.github import GitHubResolver
from moxa_persona.skills.sources.hermes import HERMES_REPO_URL, HermesResolver
from moxa_persona.skills.sources.openclaw import OPENCLAW_REPO_URL, OpenClawResolver

__all__ = [
    "GitHubResolver",
    "HERMES_REPO_URL",
    "HermesResolver",
    "OPENCLAW_REPO_URL",
    "OpenClawResolver",
    "ResolvedSkill",
    "SourceResolver",
]
