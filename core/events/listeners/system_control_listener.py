from cosmo.core.events.event_types import TTS_FINISHED

from cosmo.core.runtime.system_control import system_control

from cosmo.core.runtime.async_runtime import async_runtime


async def on_tts_finished(payload):

    async_runtime.spawn(
        system_control.execute_pending_after_tts(), name="SystemControlPending"
    )


HANDLERS = ((TTS_FINISHED, on_tts_finished),)


def register(bus) -> None:
    """Liga os handlers deste módulo (chamado pelo bootstrap)."""

    from cosmo.core.events.listeners import register_handlers

    register_handlers(bus, __name__, HANDLERS)
