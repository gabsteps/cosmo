import asyncio

from cosmo.audio.capture.audio_capture_manager import (
    audio_capture_manager
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    WAKE_WORD_DETECTED
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.core.runtime.async_runtime import (
    async_runtime
)

from cosmo.audio.tts.tts_manager import (
    tts_manager
)

from cosmo.audio.tts.tts_phrases import (
    WAKEWORD_ACK
)

from cosmo.cognition.conversation.conversation_session import (
    REASON_NO_SPEECH,
    conversation_session
)


_wakeword_flow_task = None


async def on_wake_word_detected(
    data
):

    global _wakeword_flow_task

    word = data.get(
        "word"
    )

    logger.info(
        f"Wake word detectada: {word}"
    )

    if runtime_state.should_ignore_wakeword():

        logger.info(
            "Wakeword ignorada pelo runtime_state"
        )

        return

    if (
        _wakeword_flow_task
        and not _wakeword_flow_task.done()
    ):

        logger.info(
            "Wakeword ignorada: fluxo de wakeword já em execução"
        )

        return

    _wakeword_flow_task = async_runtime.spawn(
        _handle_wakeword_flow(
            word
        ),
        name="WakewordFlow"
    )


async def _handle_wakeword_flow(
    word: str
):

    try:

        runtime_state.set_wake_detected()

        # A sessão de conversa começa na wake word (termina na volta
        # ao idle, por qualquer caminho).
        conversation_session.start(
            "wakeword"
        )

        runtime_state.set_listening()

        # Frase fixa: servida do cache do TTS após o warmup.
        await tts_manager.speak(
            WAKEWORD_ACK
        )

        result = await asyncio.wait_for(
            audio_capture_manager.capture(),
            timeout=35
        )

        if not result.speech_detected:

            # Falso positivo ou ninguém falou: volta a ouvir a wake
            # word sem transcrever e sem falar nada.
            logger.info(
                f"Nenhuma fala após a wake word "
                f"({result.stop_reason}); voltando ao idle"
            )

            conversation_session.end(
                REASON_NO_SPEECH
            )

            runtime_state.set_idle()

            return

        # Uma única transição listening -> transcribing: o
        # stt_listener só marca se este ainda não marcou (e vice-
        # versa); não sobrescreve um modo que já avançou.
        if runtime_state.mode == runtime_state.LISTENING:

            runtime_state.set_transcribing()

    except asyncio.CancelledError:

        # Desligamento: não deixa o modo preso em listening.
        runtime_state.set_idle()

        raise

    except asyncio.TimeoutError:

        logger.warning(
            "Timeout durante captura após wakeword"
        )

        runtime_state.set_idle()

    except Exception as error:

        logger.exception(
            f"Erro no fluxo de wakeword: {error}"
        )

        runtime_state.set_idle()


async_event_bus.subscribe(
    WAKE_WORD_DETECTED,
    on_wake_word_detected
)