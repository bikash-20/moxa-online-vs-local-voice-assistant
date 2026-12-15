"""Structural protocols for substituting fakes in place of UltronSystem."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, List, Optional, Protocol

if TYPE_CHECKING:
    from moxa_persona.core.config import UltronConfig
    from moxa_persona.core.events import EventBus
    from moxa_persona.engine._stubs import InferenceEngine
    from moxa_persona.security.capabilities import CapabilityPolicy
    from moxa_persona.sessions.session import SessionStore
    from moxa_persona.tools._stubs import BaseTool
    from moxa_persona.tools.storage._stubs import MemoryBackend
    from moxa_persona.traces.collector import TraceCollector
    from moxa_persona.traces.store import TraceStore


class OrchestratorDeps(Protocol):
    """Minimum surface of UltronSystem that QueryOrchestrator depends on.

    Tests can satisfy this with a lightweight class — no need to construct
    the full UltronSystem dataclass or materialize every subsystem.
    """

    config: UltronConfig
    bus: EventBus
    engine: InferenceEngine
    engine_key: str
    model: str
    agent_name: str
    tools: List[BaseTool]
    memory_backend: Optional[MemoryBackend]
    capability_policy: Optional[CapabilityPolicy]
    rate_limiter: Optional[Any]
    session_store: Optional[SessionStore]
    trace_store: Optional[TraceStore]
    trace_collector: Optional[TraceCollector]  # written by _run_agent

    # Optional attribute (getattr with default) — declared for type clarity.
    _skill_few_shot_examples: Any
