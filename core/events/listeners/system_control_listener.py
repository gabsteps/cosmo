import asyncio

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    TTS_FINISHED
)

from cosmo.core.runtime.system_control import (
    system_control
)

from cosmo.core.runtime.async_runtime import (
    async_runtime
)


async def on_tts_finished(
    payload
):

    async_runtime.spawn(
        system_control.execute_pending_after_tts(),
        name="SystemControlPending"
    )


async_event_bus.subscribe(
    TTS_FINISHED,
    on_tts_finished
)