"""Learning primitive -- router policies, reward functions, learning."""

from __future__ import annotations

from moxa_persona.learning._stubs import (
    QueryAnalyzer,
    RewardFunction,
    RouterPolicy,
    RoutingContext,
)
from moxa_persona.learning.agents.agent_evolver import AgentConfigEvolver
from moxa_persona.learning.learning_orchestrator import LearningOrchestrator
from moxa_persona.learning.optimize.llm_optimizer import LLMOptimizer
from moxa_persona.learning.optimize.optimizer import OptimizationEngine
from moxa_persona.learning.optimize.store import OptimizationStore
from moxa_persona.learning.routing.complexity import (
    ComplexityQueryAnalyzer,
    score_complexity,
)
from moxa_persona.learning.routing.heuristic_reward import HeuristicRewardFunction
from moxa_persona.learning.routing.router import (
    HeuristicRouter,
    build_routing_context,
)
from moxa_persona.learning.training.data import TrainingDataMiner
from moxa_persona.learning.training.lora import HAS_TORCH, LoRATrainer, LoRATrainingConfig


def ensure_registered() -> None:
    """Ensure all learning policies are registered in RouterPolicyRegistry."""
    from moxa_persona.learning.routing.heuristic_policy import (
        ensure_registered as _reg_heuristic,
    )

    _reg_heuristic()

    from moxa_persona.learning.routing.learned_router import (
        ensure_registered as _reg_learned,
    )

    _reg_learned()

    # Intelligence training (optional deps)
    try:
        import moxa_persona.learning.intelligence  # noqa: F401
    except ImportError:
        pass

    # Orchestrator-specific training (optional deps)
    try:
        import moxa_persona.learning.intelligence.orchestrator  # noqa: F401
    except ImportError:
        pass

    # Agent optimizers (optional deps)
    try:
        import moxa_persona.learning.agents.dspy_optimizer  # noqa: F401
    except ImportError:
        pass
    try:
        import moxa_persona.learning.agents.gepa_optimizer  # noqa: F401
    except ImportError:
        pass
    try:
        import moxa_persona.learning.agents.ace_optimizer  # noqa: F401
    except ImportError:
        pass


__all__ = [
    "AgentConfigEvolver",
    "ComplexityQueryAnalyzer",
    "HAS_TORCH",
    "HeuristicRewardFunction",
    "HeuristicRouter",
    "LLMOptimizer",
    "LearningOrchestrator",
    "LoRATrainer",
    "LoRATrainingConfig",
    "OptimizationEngine",
    "OptimizationStore",
    "QueryAnalyzer",
    "RewardFunction",
    "RouterPolicy",
    "RoutingContext",
    "TrainingDataMiner",
    "build_routing_context",
    "ensure_registered",
    "score_complexity",
]
