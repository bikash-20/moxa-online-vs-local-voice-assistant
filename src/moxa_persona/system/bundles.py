"""Bundle dataclasses that group cohesive subsystems of UltronSystem."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from moxa_persona.agents._stubs import BaseAgent
    from moxa_persona.agents.executor import AgentExecutor
    from moxa_persona.agents.manager import AgentManager
    from moxa_persona.agents.scheduler import AgentScheduler
    from moxa_persona.scheduler.scheduler import TaskScheduler
    from moxa_persona.scheduler.store import SchedulerStore
    from moxa_persona.security.audit import AuditLogger
    from moxa_persona.security.boundary import BoundaryGuard
    from moxa_persona.security.capabilities import CapabilityPolicy
    from moxa_persona.telemetry.gpu_monitor import GpuMonitor
    from moxa_persona.telemetry.store import TelemetryStore
    from moxa_persona.traces.collector import TraceCollector
    from moxa_persona.traces.store import TraceStore


@dataclass
class SecurityContext:
    """Security policy, audit, and boundary enforcement."""

    capability_policy: Optional[CapabilityPolicy] = None
    audit_logger: Optional[AuditLogger] = None
    boundary_guard: Optional[BoundaryGuard] = None
    rate_limiter: Optional[Any] = None


@dataclass
class Observability:
    """Telemetry, traces, and hardware monitoring."""

    telemetry_store: Optional[TelemetryStore] = None
    trace_store: Optional[TraceStore] = None
    trace_collector: Optional[TraceCollector] = None
    gpu_monitor: Optional[GpuMonitor] = None


@dataclass
class AgentRuntime:
    """Active agent and agent lifecycle managers."""

    agent: Optional[BaseAgent] = None
    agent_name: str = ""
    manager: Optional[AgentManager] = None
    scheduler: Optional[AgentScheduler] = None
    executor: Optional[AgentExecutor] = None


@dataclass
class Scheduling:
    """Task scheduler and its persistent store."""

    store: Optional[SchedulerStore] = None
    runner: Optional[TaskScheduler] = None
