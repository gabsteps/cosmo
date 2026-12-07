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

from cosmo.cognition.conversation.conversation_session import (
    REASON_EMPTY_TRANSCRIPT,
    conversation_session
)

from cosmo.cognition.conversation.follow_up import (
    follow_up_manager
)


async def _speak_stt_empty():

    message = (
        fallback_manager.stt_empty() or ""
    ).strip()

    if not message:

        # O TTSPipeline recusaria o texto sem mudar o modo.
        runtime_state.set_idle()

        return

    try:

        # "Fala de novo?": com a conversa ativa, a janela abre e a
        # pessoa repete sem a wake word (desligada = como antes). Não
        # mexe no modo depois: em transcribing pode já ser o turno
        # seguinte, vindo da janela.
        await tts_pipeline.speak_response(
            message,
            follow_up=follow_up_manager
        )

    except Exception as error:

        logger.warning(
            f"Falha ao falar fallback stt_empty: {error}"
        )

        # O TTSPipeline termina em idle/janela mesmo com erro; isto
        # cobre uma falha antes de ele mudar o modo.
        if runtime_state.mode == runtime_state.TRANSCRIBING:

            runtime_state.set_idle()


async def on_transcript_ready(
    payload
):

    text = payload.get(
        "text",
        ""
    ).strip()

    if (
        runtime_state.mode == runtime_state.TRANSCRIBING
        and conversation_session.in_follow_up_turn()
        and (
            not text
            or follow_up_manager.is_noise_transcript(text)
        )
    ):

        # Janela de continuação: fala não reconhecida ou só
        # interjeição costuma ser ruído/TV. Encerra calado (sem o
        # "Hã? Não ouvi" a cada barulho); a wake word volta a valer.
        logger.info(
            "Janela de continuação sem texto útil "
            f"({text!r}); encerrando a conversa sem falar"
        )

        conversation_session.end(
            REASON_EMPTY_TRANSCRIPT
        )

        runtime_state.set_idle()

        return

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

    # Rastreada: o desligamento cancela a geração (e o stream do LLM).
    async_runtime.spawn(
        conversation_pipeline.process_text(
            text
        ),
        name="ConversationPipeline"
    )


async_event_bus.subscribe(
    TRANSCRIPT_READY,
    on_transcript_ready
)
