"""External-framework subprocess backends (Hermes Agent, OpenClaw)."""

from moxa_persona.evals.backends.external.hermes_agent import HermesBackend
from moxa_persona.evals.backends.external.openclaw import OpenClawBackend

__all__ = ["HermesBackend", "OpenClawBackend"]
