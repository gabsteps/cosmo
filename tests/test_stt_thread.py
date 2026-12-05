"""
STT fora do event loop (F0.8), sem hardware e sem som:
- a transcrição Vosk roda em thread: o loop segue responsivo;
- transcrições simultâneas não usam o Vosk ao mesmo tempo;
- cancelar a transcrição volta o modo a idle (stt_listener);
- listening -> transcribing acontece uma única vez.

O KaldiRecognizer é trocado por um falso lento (o caminho real do
stt_engine, com thread e lock, é exercitado).
"""

import asyncio
import json
import os
import tempfile
import threading
import time
import wave

from cosmo.audio.stt import stt_engine as stt_engine_module

from cosmo.audio.stt.stt_engine import (
    stt_engine
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.listeners import (
    stt_listener
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)

from cosmo.tests.test_microphone_stream import (
    LogCapture
)


class FakeRecognizer:

    """KaldiRecognizer falso: cada AcceptWaveform bloqueia a thread."""

    accept_seconds = 0.05

    active = 0

    max_active = 0

    _lock = threading.Lock()

    def __init__(
        self,
        model,
        sample_rate
    ):

        self.sample_rate = sample_rate

    def AcceptWaveform(
        self,
        data
    ):

        cls = type(self)

        with cls._lock:

            cls.active += 1

            cls.max_active = max(
                cls.max_active,
                cls.active
            )

        try:

            time.sleep(
                cls.accept_seconds
            )

        finally:

            with cls._lock:
                cls.active -= 1

        return False

    def FinalResult(
        self
    ):

        return json.dumps(
            {
                "text": " teste "
            }
        )


emitted = []


async def fake_emit(
    event_name,
    data=None,
    priority=None
):

    # Sem fila e sem SQLite: só registra.
    emitted.append(
        (
            event_name,
            data
        )
    )


def write_wav(
    seconds: float
) -> str:

    handle, path = tempfile.mkstemp(
        suffix=".wav"
    )

    os.close(
        handle
    )

    with wave.open(
        path,
        "wb"
    ) as wav:

        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(
            b"\x00\x00" * int(16000 * seconds)
        )

    return path


class LoopMonitor:

    """Mede o maior intervalo entre ticks de 10ms do event loop."""

    def __init__(
        self
    ):

        self.max_gap = 0.0
        self.task = None

    async def _run(
        self
    ):

        last = time.perf_counter()

        while True:

            await asyncio.sleep(
                0.01
            )

            now = time.perf_counter()

            self.max_gap = max(
                self.max_gap,
                now - last
            )

            last = now

    def __enter__(
        self
    ):

        self.task = asyncio.create_task(
            self._run()
        )

        return self

    def __exit__(
        self,
        *exc_info
    ):

        self.task.cancel()


async def test_loop_responsive(
    wav_path: str
) -> None:

    print(
        "\n[TEST] Transcrição lenta (~1s) não bloqueia o event loop"
    )

    # 1s de áudio = 4 blocos de 8000 bytes x 0,25s.
    FakeRecognizer.accept_seconds = 0.25

    with LoopMonitor() as monitor:

        started_at = time.perf_counter()

        await asyncio.sleep(0.05)

        text = await stt_engine.transcribe(
            wav_path
        )

        elapsed = time.perf_counter() - started_at

    print(
        f"[TEST] texto='{text}' em {elapsed:.2f}s; maior pausa do "
        f"loop {monitor.max_gap * 1000:.0f}ms"
    )

    if text != "teste":
        raise AssertionError(
            f"Texto inesperado: {text!r}"
        )

    if elapsed < 0.9:
        raise AssertionError(
            "A transcrição falsa deveria levar ~1s"
        )

    if monitor.max_gap > 0.15:
        raise AssertionError(
            f"Event loop bloqueado por {monitor.max_gap:.2f}s"
        )


async def test_no_concurrent_use(
    wav_path: str
) -> None:

    print(
        "\n[TEST] Duas transcrições ao mesmo tempo: uma por vez"
    )

    FakeRecognizer.accept_seconds = 0.05
    FakeRecognizer.max_active = 0

    results = await asyncio.gather(
        stt_engine.transcribe(wav_path),
        stt_engine.transcribe(wav_path)
    )

    print(
        f"[TEST] resultados={results}, máximo simultâneo="
        f"{FakeRecognizer.max_active}"
    )

    if results != ["teste", "teste"] or FakeRecognizer.max_active != 1:
        raise AssertionError(
            "Transcrições não deveriam rodar em paralelo"
        )


async def test_cancel_returns_idle(
    wav_path: str
) -> None:

    print(
        "\n[TEST] Cancelar a transcrição volta o modo a idle"
    )

    FakeRecognizer.accept_seconds = 0.25

    emitted.clear()

    runtime_state.set_listening()

    with LoopMonitor() as monitor:

        task = asyncio.create_task(
            stt_listener.on_audio_captured(
                {
                    "file_path": wav_path
                }
            )
        )

        await asyncio.sleep(
            0.2
        )

        mode_during = runtime_state.mode

        started_at = time.perf_counter()

        task.cancel()

        try:

            await task

            cancelled = False

        except asyncio.CancelledError:

            cancelled = True

        cancel_elapsed = time.perf_counter() - started_at

    print(
        f"[TEST] modo durante={mode_during}, cancelada={cancelled} em "
        f"{cancel_elapsed * 1000:.0f}ms, modo depois={runtime_state.mode}, "
        f"maior pausa do loop {monitor.max_gap * 1000:.0f}ms"
    )

    if (
        mode_during != runtime_state.TRANSCRIBING
        or not cancelled
        or runtime_state.mode != runtime_state.IDLE
        or emitted
    ):
        raise AssertionError(
            "Cancelamento deveria voltar a idle sem emitir transcript"
        )

    if cancel_elapsed > 0.1 or monitor.max_gap > 0.15:
        raise AssertionError(
            "Cancelar não deveria esperar a thread do Vosk"
        )

    # Deixa a thread órfã terminar (o resultado é descartado).
    await asyncio.sleep(
        1.2
    )


async def test_single_transition(
    wav_path: str
) -> None:

    print(
        "\n[TEST] listening -> transcribing uma única vez"
    )

    FakeRecognizer.accept_seconds = 0.01

    for order in ("fluxo antes", "listener antes"):

        emitted.clear()

        runtime_state.set_listening()

        with LogCapture() as logs:

            if order == "fluxo antes":

                # O fluxo da wake word marca transcribing primeiro.
                if runtime_state.mode == runtime_state.LISTENING:
                    runtime_state.set_transcribing()

            await stt_listener.on_audio_captured(
                {
                    "file_path": wav_path
                }
            )

            # Mesma guarda do wakeword_listener depois da captura.
            if runtime_state.mode == runtime_state.LISTENING:
                runtime_state.set_transcribing()

        transitions = logs.messages(
            "-> transcribing"
        )

        print(
            f"[TEST] {order}: {transitions}"
        )

        if (
            len(transitions) != 1
            or "listening -> transcribing" not in transitions[0]
            or len(emitted) != 1
        ):
            raise AssertionError(
                f"{order}: deveria haver 1 transição e 1 transcript"
            )

    runtime_state.set_idle()


async def main():

    original_recognizer = stt_engine_module.KaldiRecognizer

    original_emit = async_event_bus.emit

    stt_engine_module.KaldiRecognizer = FakeRecognizer

    async_event_bus.emit = fake_emit

    wav_path = write_wav(
        1.0
    )

    try:

        await test_loop_responsive(
            wav_path
        )

        await test_no_concurrent_use(
            wav_path
        )

        await test_cancel_returns_idle(
            wav_path
        )

        await test_single_transition(
            wav_path
        )

        print(
            "\n[TEST] STT em thread validado."
        )

    finally:

        stt_engine_module.KaldiRecognizer = original_recognizer

        async_event_bus.emit = original_emit

        os.unlink(
            wav_path
        )


if __name__ == "__main__":

    asyncio.run(
        main()
    )
