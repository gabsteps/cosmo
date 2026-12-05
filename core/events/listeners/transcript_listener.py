import asyncio

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    TRANSCRIPT_READY,
)

from cosmo.cognition.conversation.conversation_pipeline import (
    conversation_pipeline
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.core.runtime.async_runtime import (
    async_runtime
)

from cosmo.core.fallback.fallback_manager import (
    fallback_manager
)

from cosmo.audio.tts.tts_pipeline import (
    tts_pipeline
)


async def _speak_stt_empty():

    try:

        await tts_pipeline.speak_response(
            fallback_manager.stt_empty()
        )

    except Exception as error:

        logger.warning(
            f"Falha ao falar fallback stt_empty: {error}"
        )

    finally:

        # O TTSPipeline já termina em idle; isto cobre o caso de
        # ele recusar o texto sem mudar o modo.
        if runtime_state.mode == runtime_state.TRANSCRIBING:

            runtime_state.set_idle()


async def on_transcript_ready(
    payload
):

    text = payload.get(
        "text",
        ""
    ).strip()

    if not text:

        if runtime_state.mode != runtime_state.TRANSCRIBING:

            logger.info(
                "transcript_ready ignorado: texto vazio"
            )

            return

        # Houve fala, mas o STT não reconheceu nada: responde com
        # o fallback stt_empty. O TTSPipeline sempre termina em
        # cooldown -> idle (mesmo com erro), então a wake word volta.
        logger.info(
            "Transcrição vazia: respondendo com fallback stt_empty"
        )

        async_runtime.spawn(
            _speak_stt_empty(),
            name="TTSResponse"
        )

        return

    if not runtime_state.can_start_thinking():
        logger.info(
            "Transcript ignorado: geração de resposta já em andamento"
        )
        return

    logger.info(
        f"Processando transcript em background: {text}"
    )

    runtime_state.set_thinking(
        text
    )

    asyncio.create_task(
        conversation_pipeline.process_text(
            text
        )
    )


async_event_bus.subscribe(
    TRANSCRIPT_READY,
    on_transcript_ready
)