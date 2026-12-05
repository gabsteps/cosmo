"""
Logs de calibração da wake word (F0.8), sem hardware: microfone e
engine falsos alimentam o loop real do WakewordManager.
- "ouvido sem wake" em INFO no máximo 1x a cada 10s (resto DEBUG),
  sem o texto por padrão (wakeword.log_unheard_text=false: só a
  contagem de palavras) e com o texto se ligado;
- a detecção loga o texto do Vosk, parcial/final, pico e ruído.
"""

import asyncio
import collections
import logging
import time

from cosmo.audio.input.microphone_stream import (
    AudioChunk
)

from cosmo.audio.wakeword import wakeword_manager as manager_module

from cosmo.audio.wakeword.wakeword_manager import (
    wakeword_manager
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.tests.test_microphone_stream import (
    LogCapture
)


class FakeSubscription:

    def __init__(
        self,
        chunks
    ):

        self.chunks = chunks
        self.closed = False

    async def read(
        self,
        timeout=None
    ):

        if self.chunks:
            return self.chunks.popleft()

        await asyncio.sleep(
            timeout or 0.05
        )

        return None

    def close(
        self
    ):

        self.closed = True


class FakeMicrophone:

    noise_floor = 155.0

    def __init__(
        self,
        chunks
    ):

        self.chunks = collections.deque(
            chunks
        )

    def subscribe(
        self,
        name,
        *args,
        **kwargs
    ):

        return FakeSubscription(
            self.chunks
        )

    def threshold(
        self,
        base
    ):

        return base


class FakeEngine:

    """Devolve, por chunk, (palavra detectada, resultado do Vosk)."""

    def __init__(
        self,
        script
    ):

        self.script = collections.deque(
            script
        )

        self._last_result = None

    def reset(
        self
    ):

        self._last_result = None

    def process_audio(
        self,
        audio_data,
        rms=None,
        energy_threshold=None
    ):

        if not self.script:
            return None

        word, self._last_result = self.script.popleft()

        return word

    def take_last_result(
        self
    ):

        result = self._last_result

        self._last_result = None

        return result


def chunk(
    level: float
) -> AudioChunk:

    return AudioChunk(
        raw=b"\x00\x00" * 2048,
        filtered=b"\x00\x00" * 2048,
        rms_raw=level,
        rms_filtered=level,
        captured_at=time.monotonic()
    )


emitted = []


async def fake_emit(
    event_name,
    data=None,
    priority=None
):

    emitted.append(
        (
            event_name,
            data
        )
    )


async def run_mode(
    log_unheard_text: bool
) -> None:

    print(
        f"\n[TEST] Logs de calibração da wake word "
        f"(log_unheard_text={log_unheard_text})"
    )

    emitted.clear()

    microphone = FakeMicrophone(
        [
            chunk(3000.0),
            chunk(2500.0),
            chunk(180.0),
            chunk(3800.0)
        ]
    )

    engine = FakeEngine(
        [
            (None, ("bom dia pessoal", True)),
            (None, ("tudo bem", True)),
            (None, None),
            ("cosmo", ("oi cosmo", False))
        ]
    )

    original_engine = manager_module.wakeword_engine
    original_microphone = wakeword_manager.microphone
    original_emit = async_event_bus.emit

    manager_module.wakeword_engine = engine
    wakeword_manager.microphone = microphone
    async_event_bus.emit = fake_emit

    original_log_text = wakeword_manager.log_unheard_text

    wakeword_manager.log_unheard_text = log_unheard_text
    wakeword_manager._last_unheard_log_at = None
    wakeword_manager._unheard_suppressed = 0

    runtime_state.set_idle()

    wakeword_manager.running = False

    try:

        with LogCapture() as logs:

            task = asyncio.create_task(
                wakeword_manager.start()
            )

            deadline = time.perf_counter() + 3

            while not emitted and time.perf_counter() < deadline:

                await asyncio.sleep(
                    0.02
                )

            task.cancel()

            try:
                await task

            except asyncio.CancelledError:
                pass

        unheard_info = logs.messages(
            "ouvido sem wake"
        )

        unheard_debug = logs.messages(
            "ouvido sem wake",
            level=logging.DEBUG
        )

        detection = logs.messages(
            "Wakeword detectada pelo engine"
        )

        print(
            f"[TEST] INFO={unheard_info} DEBUG={unheard_debug}"
        )

        print(
            f"[TEST] detecção={detection}"
        )

        if log_unheard_text:

            expected_info = "ouvido sem wake: 'bom dia pessoal' (pico 3000)"
            expected_debug = "ouvido sem wake: 'tudo bem' (pico 3000)"

        else:

            expected_info = "ouvido sem wake: 3 palavra(s) (pico 3000)"
            expected_debug = "ouvido sem wake: 2 palavra(s) (pico 3000)"

        if not log_unheard_text and any(
            "bom dia" in message or "tudo bem" in message
            for _, message in logs.records
        ):
            raise AssertionError(
                "Com log_unheard_text=false o texto ambiente não "
                "pode ir para o log (nem DEBUG)"
            )

        if unheard_info != [expected_info]:
            raise AssertionError(
                "Deveria logar 1 'ouvido sem wake' em INFO"
            )

        if unheard_debug != [expected_debug]:
            raise AssertionError(
                "O 2º em menos de 10s deveria ir para DEBUG"
            )

        if (
            len(detection) != 1
            or "parcial: 'oi cosmo'" not in detection[0]
            or "pico RMS 3800" not in detection[0]
            or "ruído de fundo 155" not in detection[0]
        ):
            raise AssertionError(
                "Log da detecção sem texto/parcial/pico/ruído"
            )

        if len(emitted) != 1 or emitted[0][1] != {"word": "cosmo"}:
            raise AssertionError(
                f"Deveria emitir 1 detecção: {emitted}"
            )

    finally:

        wakeword_manager.log_unheard_text = original_log_text

        manager_module.wakeword_engine = original_engine
        wakeword_manager.microphone = original_microphone
        async_event_bus.emit = original_emit

        runtime_state.set_idle()


async def main():

    if wakeword_manager.log_unheard_text is not False:
        raise AssertionError(
            "wakeword.log_unheard_text deveria ser false por padrão"
        )

    await run_mode(
        False
    )

    await run_mode(
        True
    )

    print(
        "\n[TEST] Logs de calibração da wake word validados."
    )


if __name__ == "__main__":

    asyncio.run(
        main()
    )
