from cosmo.audio.stt.stt_manager import (
    stt_manager
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    AUDIO_CAPTURED
)
from cosmo.core.runtime.runtime_state import(
    runtime_state
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.cognition.conversation.conversation_session import (
    REASON_STT_ERROR,
    conversation_session
)


async def on_audio_captured(data):

    file_path = data["file_path"]

    # Uma única transição: o fluxo da wake word já marca
    # transcribing quando a captura volta com fala, e este evento
    # pode chegar antes ou depois disso.
    if runtime_state.mode != runtime_state.TRANSCRIBING:

        runtime_state.set_transcribing()

    completed = False

    try:

        await stt_manager.transcribe(
            file_path
        )

        completed = True

    except Exception as error:

        logger.exception(
            f"Falha na transcrição: {error}"
        )

    finally:

        # STT falhou/cancelado: não deixa o modo preso em
        # transcribing (a wake word só escuta em idle). No fluxo
        # normal o transcript_listener segue o caminho.
        if (
            not completed
            and runtime_state.mode == runtime_state.TRANSCRIBING
        ):

            logger.info(
                "Transcrição não concluída; voltando ao idle"
            )

            conversation_session.end(
                REASON_STT_ERROR
            )

            runtime_state.set_idle()


async_event_bus.subscribe(
    AUDIO_CAPTURED,
    on_audio_captured
)
