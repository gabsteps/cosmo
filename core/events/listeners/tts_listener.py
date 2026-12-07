import asyncio

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    RESPONSE_GENERATED
)

from cosmo.audio.tts.tts_pipeline import (
    tts_pipeline
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.runtime.async_runtime import (
    async_runtime
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.cognition.conversation.follow_up import (
    follow_up_manager
)


async def on_response_generated(
    payload
):

    stream = payload.get(
        "stream"
    )

    if stream is not None:

        # Fala em partes (F1.5): as frases chegam enquanto o LLM escreve.
        logger.info(
            "TTS em partes será executado em background"
        )

        task = async_runtime.spawn(
            tts_pipeline.speak_stream(
                stream,
                follow_up=follow_up_manager
            ),
            name="TTSResponse"
        )

        task.add_done_callback(
            _handle_tts_task_result
        )

        return

    text = (payload.get(
        "text",
        ""
    ) or "").strip()

    if not text:
        logger.warning(
            "response_generated ignorado: texto vazio"
        )

        # Nada a falar: não deixa o modo preso em thinking (a wake
        # word só escuta em idle). Com a interjeição (F3.7) tocando,
        # só depois que ela acabar.
        if runtime_state.mode == runtime_state.THINKING:

            from cosmo.cognition.response.response_generator import (
                playing_interjection
            )

            pending = playing_interjection()

            if pending is None:
                runtime_state.set_idle()

            else:
                async_runtime.spawn(
                    _idle_after(pending),
                    name="IdleAfterInterjection"
                )

        return

    logger.info(
        "TTS será executado em background"
    )

    # Rastreada pelo runtime: cancelada cedo no shutdown
    # (o cancelamento mata o aplay em andamento).
    # Ao fim da fala, a janela de continuação abre se a conversa
    # seguir (follow_up_manager decide; desligada = como antes).
    task = async_runtime.spawn(
        tts_pipeline.speak_response(
            text,
            follow_up=follow_up_manager,
            emotion=payload.get("emotion")
        ),
        name="TTSResponse"
    )

    task.add_done_callback(
        _handle_tts_task_result
    )


async def _idle_after(
    task
) -> None:

    await asyncio.wait({task})

    if runtime_state.mode == runtime_state.THINKING:

        from cosmo.audio.wakeword.wakeword_engine import (
            wakeword_engine
        )

        runtime_state.set_idle()

        # O que a wake word ouviu da interjeição não vale.
        wakeword_engine.reset()


def _handle_tts_task_result(
    task
):

    if task.cancelled():

        # Cancelamento (ex.: desligamento) não é erro.
        logger.info(
            "Task de TTS cancelada"
        )

        return

    try:
        task.result()

    except Exception as error:
        logger.exception(
            f"Task de TTS falhou: {error}"
        )


async_event_bus.subscribe(
    RESPONSE_GENERATED,
    on_response_generated
)
