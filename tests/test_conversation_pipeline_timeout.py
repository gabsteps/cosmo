import asyncio
import time

from cosmo.cognition.conversation.conversation_pipeline import (
    ConversationPipeline
)

from cosmo.core.fallback.fallback_manager import (
    fallback_manager
)


class SlowFakeLLMProvider:

    def __init__(
        self,
        delay_seconds: float
    ):

        self.delay_seconds = delay_seconds
        self.calls = 0

    async def generate(
        self,
        messages
    ):

        self.calls += 1

        await asyncio.sleep(
            self.delay_seconds
        )

        return "Resposta lenta fake."


class BrokenFakeLLMProvider:

    def __init__(
        self
    ):

        self.calls = 0

    async def generate(
        self,
        messages
    ):

        self.calls += 1

        raise RuntimeError(
            "Falha fake do provider"
        )


class CapturingPipeline(ConversationPipeline):

    def __init__(
        self,
        llm_provider,
        timeout_seconds: float
    ):

        super().__init__(
            llm_provider=llm_provider,
            timeout_seconds=timeout_seconds
        )

        self.responses = []

    async def _emit_response(
        self,
        response_text: str,
        source_text: str
    ) -> None:

        self.responses.append(
            {
                "text": response_text,
                "source_text": source_text
            }
        )


TEST_TEXT = (
    "me explique como funcionam os buracos negros"
)


async def test_timeout_emits_fallback():

    print(
        "\n[TEST] Validando fallback de timeout do ConversationPipeline"
    )

    provider = SlowFakeLLMProvider(
        delay_seconds=5.0
    )

    pipeline = CapturingPipeline(
        llm_provider=provider,
        timeout_seconds=0.5
    )

    started_at = time.perf_counter()

    await pipeline.process_text(
        TEST_TEXT
    )

    elapsed = time.perf_counter() - started_at

    print(
        f"[TEST] process_text retornou em {elapsed:.3f}s"
    )

    print(
        f"[TEST] respostas emitidas: {pipeline.responses}"
    )

    if provider.calls != 1:
        raise AssertionError(
            f"Provider fake deveria ser chamado 1 vez, "
            f"foi chamado {provider.calls} vez(es). "
            f"O texto de teste caiu em comando local?"
        )

    if len(pipeline.responses) != 1:
        raise AssertionError(
            f"Esperada 1 resposta emitida, "
            f"recebidas {len(pipeline.responses)}"
        )

    response_text = pipeline.responses[0]["text"]

    if response_text != fallback_manager.llm_timeout():
        raise AssertionError(
            f"Esperada resposta de timeout, recebido: {response_text}"
        )

    if elapsed > 3.0:
        raise AssertionError(
            f"Timeout não foi respeitado: {elapsed:.3f}s"
        )

    print(
        "[TEST] Fallback de timeout emitido corretamente."
    )


async def test_error_emits_fallback():

    print(
        "\n[TEST] Validando fallback de erro do ConversationPipeline"
    )

    provider = BrokenFakeLLMProvider()

    pipeline = CapturingPipeline(
        llm_provider=provider,
        timeout_seconds=0.5
    )

    await pipeline.process_text(
        TEST_TEXT
    )

    print(
        f"[TEST] respostas emitidas: {pipeline.responses}"
    )

    if len(pipeline.responses) != 1:
        raise AssertionError(
            f"Esperada 1 resposta emitida, "
            f"recebidas {len(pipeline.responses)}"
        )

    response_text = pipeline.responses[0]["text"]

    if response_text not in (
        fallback_manager.llm_error(),
        fallback_manager.unknown_error(),
    ):
        raise AssertionError(
            f"Esperada resposta de erro, recebido: {response_text}"
        )

    print(
        "[TEST] Fallback de erro emitido corretamente."
    )


async def main():

    await test_timeout_emits_fallback()

    await test_error_emits_fallback()

    print(
        "\n[TEST] ConversationPipeline timeout/erro validados."
    )


if __name__ == "__main__":

    asyncio.run(
        main()
    )
