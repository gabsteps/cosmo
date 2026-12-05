import asyncio
import math
import threading
import time

from cosmo.audio.input.microphone_stream import (
    MicrophoneStream
)

from cosmo.audio.capture.audio_capture_manager import (
    AudioCaptureManager,
    chunks_for
)

from cosmo.tests.test_microphone_stream import (
    CHUNK_SIZE,
    SAMPLE_RATE,
    FakePyAudio,
    chunk_index,
    make_chunk
)


CHUNK_SECONDS = CHUNK_SIZE / SAMPLE_RATE


def silence(
    index: int
) -> bytes:

    # Zumbido de 60 Hz: some no RMS filtrado.
    return make_chunk(
        index,
        amplitude=300.0,
        frequency=60.0
    )


def loud(
    index: int
) -> bytes:

    # Fala/eco: 1 kHz passa pelo filtro (RMS filtrado ~2100).
    return make_chunk(
        index,
        amplitude=3000.0,
        frequency=1000.0
    )


class ScriptedStream:

    """
    Stream falso: entrega 1 chunk de silêncio, espera a captura se
    inscrever (start_script), entrega o roteiro e depois silêncio.
    """

    def __init__(
        self,
        script: list,
        pre_script: list | None = None
    ):

        self.script = script
        # Chunks antes da inscrição (vão para o pré-roll).
        self.pre_script = pre_script or [silence]
        self.pre_position = 0
        self.started = threading.Event()
        self.position = 0
        self.index = 1000

    def start_script(
        self
    ) -> None:

        self.started.set()

    def read(
        self,
        chunk_size,
        exception_on_overflow=False
    ):

        time.sleep(
            0.002
        )

        if self.pre_position < len(self.pre_script):

            builder = self.pre_script[self.pre_position]

            self.pre_position += 1

            return builder(500 + self.pre_position - 1)

        # Depois do pré-roteiro (que aquece o microfone), a leitura
        # espera a captura se inscrever: o 1º chunk ao vivo que ela
        # recebe é sempre o 1º do roteiro (teste determinístico).
        self.started.wait(
            5.0
        )

        if self.started.is_set() and self.position < len(self.script):

            builder = self.script[self.position]

            self.position += 1

            return builder(self.position - 1)

        self.index += 1

        return silence(
            self.index
        )

    def stop_stream(
        self
    ):
        pass

    def close(
        self
    ):
        pass


async def run_capture(
    script: list,
    ignore_start_seconds: float = 0.35,
    no_speech_timeout_seconds: float = 6.0,
    pre_script: list | None = None,
    preroll_seconds: float = 0.0
):

    stream = ScriptedStream(
        script,
        pre_script
    )

    fake_audio = FakePyAudio(
        stream=stream
    )

    service = MicrophoneStream(
        pyaudio_factory=lambda: fake_audio
    )

    service.sample_rate = SAMPLE_RATE
    service.chunk_size = CHUNK_SIZE
    service.channels = 1
    service.chunk_seconds = CHUNK_SECONDS
    service.warmup_discard_seconds = 0.0
    service.warmup_max_extra_seconds = 0.0

    capture = AudioCaptureManager()

    capture.microphone = service
    capture.sample_rate = SAMPLE_RATE
    capture.chunk_size = CHUNK_SIZE
    capture.silence_threshold = 450
    capture.silence_timeout = 1.5
    capture.max_record_seconds = 30
    capture.max_silent_chunks = chunks_for(1.5, SAMPLE_RATE, CHUNK_SIZE)
    capture.max_chunks = int(30 * SAMPLE_RATE / CHUNK_SIZE)
    capture.preroll_seconds = preroll_seconds
    capture.use_filtered_audio = False
    capture.ignore_start_seconds = ignore_start_seconds
    capture.no_speech_timeout_seconds = no_speech_timeout_seconds

    service_task = asyncio.create_task(
        service.start()
    )

    # Microfone aquecido e pré-roteiro lido antes da captura.
    while len(service._recent_chunks) < len(stream.pre_script):
        await asyncio.sleep(0.01)

    record_task = asyncio.create_task(
        capture.record()
    )

    while not service._subscribers:
        await asyncio.sleep(0.001)

    stream.start_script()

    result = await asyncio.wait_for(
        record_task,
        timeout=10
    )

    service_task.cancel()

    try:
        await service_task

    except asyncio.CancelledError:
        pass

    return result


async def main():

    print(
        "\n[TEST] Silêncio arredondado para cima (>= silence_timeout)"
    )

    max_silent = chunks_for(1.5, SAMPLE_RATE, CHUNK_SIZE)

    configured = AudioCaptureManager()

    print(
        f"[TEST] 1,5s -> {max_silent} chunks "
        f"({max_silent * CHUNK_SECONDS:.3f}s); configurado: "
        f"{configured.max_silent_chunks} chunks para "
        f"{configured.silence_timeout}s"
    )

    if max_silent != 12 or max_silent * CHUNK_SECONDS < 1.5:
        raise AssertionError(
            "1,5s de silêncio deveria dar 12 chunks (1,536s)"
        )

    if (
        configured.max_silent_chunks
        != math.ceil(
            configured.silence_timeout
            * configured.sample_rate
            / configured.chunk_size
        )
        or configured.max_silent_chunks * configured.chunk_size
        / configured.sample_rate < configured.silence_timeout
    ):
        raise AssertionError(
            "max_silent_chunks deveria cobrir o silence_timeout"
        )

    # Exato não sobra chunk: 1,024s = 8 chunks.
    if chunks_for(8 * CHUNK_SECONDS, SAMPLE_RATE, CHUNK_SIZE) != 8:
        raise AssertionError(
            "Tempo múltiplo do chunk não deveria ganhar 1 chunk extra"
        )

    # 6,0s / 0,128s -> o 47º chunk completa 6s.
    no_speech_chunks = 47

    print(
        "\n[TEST] Eco do 'sim?' no início não marca fala"
    )

    echo_only = [loud, loud, loud]

    result = await run_capture(
        echo_only
    )

    frames = result.frames

    print(
        f"[TEST] só eco: {len(frames)} frame(s) devolvido(s)"
    )

    if frames or result.stop_reason != "nenhuma fala":
        raise AssertionError(
            "Eco no início não deveria contar como fala"
        )

    print(
        "\n[TEST] Sem ignorar o início, o mesmo eco marcaria fala"
    )

    result = await run_capture(
        echo_only,
        ignore_start_seconds=0.0
    )

    frames = result.frames

    print(
        f"[TEST] eco sem ignorar: {len(frames)} frame(s)"
    )

    if len(frames) != 3 + max_silent:
        raise AssertionError(
            f"Esperado {3 + max_silent} frames, veio {len(frames)}"
        )

    print(
        "\n[TEST] Eco + fala real: grava tudo e para no silêncio"
    )

    script = (
        [loud] * 3
        + [silence] * 5
        + [loud] * 10
    )

    result = await run_capture(
        script
    )

    frames = result.frames

    expected = 3 + 5 + 10 + max_silent

    indexes = [
        chunk_index(frame)
        for frame in frames[:3]
    ]

    print(
        f"[TEST] eco+fala: {len(frames)} frame(s), primeiros={indexes}"
    )

    if len(frames) != expected:
        raise AssertionError(
            f"Esperado {expected} frames, veio {len(frames)}"
        )

    if indexes != [0, 1, 2]:
        raise AssertionError(
            "O eco deveria continuar gravado no início"
        )

    # Fala do 9º ao 18º chunk: começa em 8 x 0,128s, dura 10 chunks.
    print(
        f"[TEST] início da fala {result.speech_start_seconds:.3f}s, "
        f"duração {result.speech_seconds:.3f}s"
    )

    if (
        abs(result.speech_start_seconds - 8 * CHUNK_SECONDS) > 1e-6
        or abs(result.speech_seconds - 10 * CHUNK_SECONDS) > 1e-6
    ):
        raise AssertionError(
            "Início/duração da fala errados no resultado da captura"
        )

    print(
        "\n[TEST] Sem fala nenhuma: encerra em 6s com WAV vazio"
    )

    started_at = time.perf_counter()

    result = await run_capture(
        []
    )

    print(
        f"[TEST] sem fala: motivo='{result.stop_reason}', "
        f"{result.recorded_chunks} chunk(s) "
        f"(~{result.recorded_chunks * CHUNK_SECONDS:.2f}s de áudio), "
        f"{len(result.frames)} frame(s) devolvido(s) "
        f"(em {time.perf_counter() - started_at:.2f}s de teste)"
    )

    if (
        result.stop_reason != "nenhuma fala"
        or result.recorded_chunks != no_speech_chunks
        or result.speech_detected
        or result.frames
    ):
        raise AssertionError(
            "Sem fala deveria parar por 'nenhuma fala' em 47 chunks (6s)"
        )

    print(
        "\n[TEST] Fala que começa perto do limite (5,9s) segue gravando"
    )

    late = (
        [silence] * (no_speech_chunks - 2)
        + [loud] * 4
    )

    result = await run_capture(
        late
    )

    frames = result.frames

    expected = no_speech_chunks - 2 + 4 + max_silent

    print(
        f"[TEST] fala tardia: {len(frames)} frame(s)"
    )

    if len(frames) != expected:
        raise AssertionError(
            f"Esperado {expected} frames, veio {len(frames)}"
        )

    print(
        "\n[TEST] Pré-roll 0,3s com eco: pré-roll + 0,35s ignorados"
    )

    # Eco do "sim?" antes da inscrição (vai para o pré-roll) e
    # logo depois dela.
    result = await run_capture(
        [loud] * 3,
        pre_script=[silence, loud, loud],
        preroll_seconds=0.3
    )

    print(
        f"[TEST] pré-roll com eco: pré-roll={result.preroll_chunks}, "
        f"motivo='{result.stop_reason}', chunks={result.recorded_chunks}"
    )

    if (
        result.preroll_chunks != 2
        or result.speech_detected
        or result.recorded_chunks != 2 + no_speech_chunks
    ):
        raise AssertionError(
            "Eco no pré-roll e nos 0,35s seguintes não deveria ser fala"
        )

    print(
        "\n[TEST] Pré-roll guarda o início da fala"
    )

    result = await run_capture(
        [loud] * 10,
        pre_script=[silence, silence, loud],
        preroll_seconds=0.3
    )

    indexes = [
        chunk_index(frame)
        for frame in result.frames[:2]
    ]

    print(
        f"[TEST] pré-roll com fala: primeiros={indexes}, "
        f"motivo='{result.stop_reason}'"
    )

    if (
        not result.speech_detected
        or indexes != [501, 502]
        or result.stop_reason != "silêncio"
    ):
        raise AssertionError(
            "O pré-roll deveria ficar no início da gravação"
        )

    print(
        "\n[TEST] Captura com eco e sem fala validada."
    )


if __name__ == "__main__":

    asyncio.run(
        main()
    )
