"""Benchmarking framework for Ultron inference engines."""

from __future__ import annotations

from moxa_persona.bench._stubs import BaseBenchmark, BenchmarkResult, BenchmarkSuite
from moxa_persona.core.registry import BenchmarkRegistry


def ensure_registered() -> None:
    """Ensure all benchmark implementations are registered."""
    from moxa_persona.bench.energy import ensure_registered as _reg_energy
    from moxa_persona.bench.latency import ensure_registered as _reg_latency
    from moxa_persona.bench.throughput import ensure_registered as _reg_throughput

    _reg_latency()
    _reg_throughput()
    _reg_energy()


# Trigger registration on import
ensure_registered()

__all__ = [
    "BaseBenchmark",
    "BenchmarkRegistry",
    "BenchmarkResult",
    "BenchmarkSuite",
    "ensure_registered",
]
