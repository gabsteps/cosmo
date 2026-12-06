"""
on_transcript_ready não bloqueia e a conversa roda em background.

Usa um LLM falso: o teste nunca chama o roteador real (nem a rede,
nem o modelo local).
"""

import asyncio
import time

from cosmo.core.events.listeners.transcript_listener import (
    on_transcript_ready
)

from cosmo.cognition.conversation.conversation_pipeline import (
    conversation_pipeline
)

from cosmo.cognition.conversation.conversation_manager import (
    conversation_manager
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)


class FakeLLM:

    def __init__(self):
        self.calls = 0

    async def generate(self, messages):
        self.calls += 1
        await asyncio.sleep(0.2)
        return "Resposta falsa do LLM."


async def main():

    fake = FakeLLM()
    responses = []

    async def capture(response_text, source_text):
        responses.append((response_text, source_text))

    original_provider = conversation_pipeline.llm_provider
    original_emit = conversation_pipeline._emit_response

    conversation_pipeline.set_llm_provider(fake)
    conversation_pipeline._emit_response = capture

    conversation_manager.clear()
    runtime_state.set_idle()

    try:
        started_at = time.time()

        await on_transcript_ready(
            {
                "text": "faça uma piada curta"
            }
        )

        elapsed = time.time() - started_at

        print(
            f"on_transcript_ready retornou em {elapsed:.3f}s"
        )

        assert elapsed < 0.5, "on_transcript_ready não pode esperar o LLM"

        deadline = time.time() + 10

        while not responses and time.time() < deadline:
            await asyncio.sleep(0.05)

        assert responses == [
            ("Resposta falsa do LLM.", "faça uma piada curta")
        ], responses
        assert fake.calls == 1

    finally:
        conversation_pipeline.set_llm_provider(original_provider)
        conversation_pipeline._emit_response = original_emit
        conversation_manager.clear()
        runtime_state.set_idle()

    print(
        "[TEST] transcript em background com LLM falso validado com sucesso."
    )


asyncio.run(main())
