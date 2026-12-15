"""MoxaAgent — routes channel messages (Telegram) through the Moxa brain.

The brain adds Gmail (read + approval-gated send), Google Classroom, Calendar,
and live data tools on top of OmniRoute / OpenRouter / local Ollama; see
``moxa_persona.server.moxa_brain``.
"""

from __future__ import annotations

from typing import Any, Optional

from moxa_persona.agents._stubs import AgentContext, AgentResult, BaseAgent
from moxa_persona.core.registry import AgentRegistry


@AgentRegistry.register("moxa")
@AgentRegistry.register("ultron")
class MoxaAgent(BaseAgent):
    agent_id = "moxa"

    def run(
        self, input: str, context: Optional[AgentContext] = None, **kwargs: Any
    ) -> AgentResult:
        from moxa_persona.engine._openai_compat import messages_to_dicts
        from moxa_persona.server.moxa_brain import reply

        self._emit_turn_start(input)
        messages = messages_to_dicts(self._build_messages(input, context))
        # ponytail: one draft slot for the channel; Telegram is locked to one chat.
        text, _ = reply("telegram", messages)
        from moxa_persona.engine.openai_compat_engines import OmniRouteEngine

        text = OmniRouteEngine._persona(text)  # name swapped in by the channel
        self._emit_turn_end(content_length=len(text))
        return AgentResult(content=text, turns=1)


UltronAgent = MoxaAgent

__all__ = ["MoxaAgent", "UltronAgent"]
