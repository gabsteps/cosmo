import asyncio
import threading
import time

from cosmo.audio.input import microphone_stream as microphone_module

from cosmo.audio.input.microphone_stream import (
    MicrophoneStream
)

from cosmo.audio.wakeword.wakeword_manager import (
    wakeword_manager
)

from cosmo.core.runtime.runtime_state import (
    runtime_state
)


# O stream agora é do serviço único de microfone
# (audio/input/microphone_stream.py); a wake word só se inscreve.


class FakeStream:

    """
    Stream falso do PyAudio: read() bloqueia em thread e registra
    se stop_stream()/close() foram chamados durante uma leitura.
    """

    def __init__(
        self,
        read_seconds: float
    ):

        self.read_seconds = read_seconds
        self.reading = threading.Event()
        self.read_count = 0
        self.closed = False
        self.closed_during_read = False

    def read(
        self,
        chunk_size,
        exception_on_overflow=False
    ):

        self.reading.set()

        try:

            time.sleep(
                self.read_seconds
            )

            self.read_count += 1

            return b"\x00" * (chunk_size * 2)

        finally:

            self.reading.clear()

    def stop_stream(
        self
    ):

        if self.reading.is_set():
            self.closed_during_read = True

    def close(
        self
    ):

        if self.reading.is_set():
            self.closed_during_read = True

        self.closed = True


class FakePyAudio:

    def __init__(
        self,
        stream
    ):

        self.stream = stream
        self.terminated = False

    def get_device_count(
        self
    ):

        return 1

    def get_device_info_by_index(
        self,
        index
    ):

        return {
            "index": 0,
            "name": "default",
            "maxInputChannels": 32
        }

    def open(
        self,
        **kwargs
    ):

        return self.stream

    def terminate(
        self
    ):

        self.terminated = True


async def run_case(
    read_seconds: float,
    max_stop_seconds: float
) -> tuple[FakeStream, FakePyAudio]:

    stream = FakeStream(
        read_seconds=read_seconds
    )

    fake_audio = FakePyAudio(
        stream
    )

    service = MicrophoneStream(
        pyaudio_factory=lambda: fake_audio
    )

    runtime_state.set_idle()

    task = asyncio.create_task(
        service.start()
    )

    # Espera uma leitura estar em andamento na thread.
    for _ in range(200):

        if stream.reading.is_set():
            break

        await asyncio.sleep(
            0.01
        )

    if not stream.reading.is_set():
        raise AssertionError(
            "Leitura falsa não começou"
        )

    started_at = time.perf_counter()

    task.cancel()

    try:
        await task

    except asyncio.CancelledError:
        pass

    elapsed = time.perf_counter() - started_at

    print(
        f"[TEST] read={read_seconds}s -> cancelamento concluído em "
        f"{elapsed:.3f}s (fechado={stream.closed}, "
        f"fechado_durante_read={stream.closed_during_read})"
    )

    if stream.closed_during_read:
        raise AssertionError(
            "Stream foi fechado com leitura em andamento"
        )

    if elapsed > max_stop_seconds:
        raise AssertionError(
            f"Cancelamento demorou demais: {elapsed:.3f}s"
        )

    return stream, fake_audio


async def check_wakeword_does_not_open_stream():

    """
    A wake word não abre stream: cancelar a task dela é imediato
    e só fecha a inscrição.
    """

    runtime_state.set_idle()

    wakeword_manager.running = False

    task = asyncio.create_task(
        wakeword_manager.start()
    )

    await asyncio.sleep(
        0.2
    )

    if wakeword_manager._subscription is None:
        raise AssertionError(
            "Wake word deveria estar inscrita no microfone"
        )

    started_at = time.perf_counter()

    task.cancel()

    try:
        await task

    except asyncio.CancelledError:
        pass

    elapsed = time.perf_counter() - started_at

    print(
        f"[TEST] wake word cancelada em {elapsed:.3f}s "
        f"(inscrição={wakeword_manager._subscription})"
    )

    if wakeword_manager._subscription is not None:
        raise AssertionError(
            "Inscrição da wake word deveria ser fechada"
        )

    if elapsed > 0.5:
        raise AssertionError(
            "Cancelar a wake word não deveria esperar leitura"
        )


async def main():

    print(
        "\n[TEST] Leitura normal: fecha só depois do read retornar"
    )

    stream, fake_audio = await run_case(
        read_seconds=0.5,
        max_stop_seconds=1.5
    )

    if not stream.closed:
        raise AssertionError(
            "Stream deveria ter sido fechado após a leitura"
        )

    if not fake_audio.terminated:
        raise AssertionError(
            "PyAudio deveria ser encerrado após fechar o stream"
        )

    print(
        "\n[TEST] Leitura travada: abandona o stream sem fechar em ~2s"
    )

    stream, fake_audio = await run_case(
        read_seconds=4.0,
        max_stop_seconds=microphone_module.PENDING_READ_TIMEOUT + 0.5
    )

    if stream.closed:
        raise AssertionError(
            "Stream travado não deveria ter sido fechado"
        )

    if fake_audio.terminated:
        raise AssertionError(
            "PyAudio não deveria ser encerrado com leitura travada"
        )

    # Deixa a thread travada terminar antes de sair.
    await asyncio.sleep(
        2.5
    )

    print(
        "\n[TEST] Wake word só se inscreve no microfone"
    )

    await check_wakeword_does_not_open_stream()

    print(
        "\n[TEST] Fechamento do stream do microfone sem corrida validado."
    )


if __name__ == "__main__":

    asyncio.run(
        main()
    )
