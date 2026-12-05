import asyncio
import logging
import math
import threading
import time

import numpy as np

from cosmo.audio.input.microphone_stream import (
    MicrophoneStream
)


SAMPLE_RATE = 16000
CHUNK_SIZE = 2048


DEVICES = [
    {"name": "HDA Intel PCH: ALC256 Analog (hw:0,0)", "maxInputChannels": 2},
    {"name": "HDMI 0 (hw:0,3)", "maxInputChannels": 0},
    {"name": "pulse", "maxInputChannels": 32},
    {"name": "default", "maxInputChannels": 32},
]


def make_chunk(
    index: int,
    dc: float = 0.0,
    amplitude: float = 300.0,
    frequency: float = 60.0
) -> bytes:

    """
    Chunk único por índice: a 1ª amostra carrega o índice.
    """

    t = (
        np.arange(CHUNK_SIZE) + index * CHUNK_SIZE
    ) / SAMPLE_RATE

    samples = dc + amplitude * np.sin(
        2 * math.pi * frequency * t
    )

    samples[0] = index

    return np.clip(
        samples,
        -32768,
        32767
    ).astype(
        "<i2"
    ).tobytes()


def chunk_index(
    data: bytes
) -> int:

    return int(
        np.frombuffer(data, dtype="<i2")[0]
    )


class FakeStream:

    """
    Stream falso: entrega os chunks pré-gerados em sequência e,
    acabados, chunks de silêncio a cada ~10ms.
    """

    def __init__(
        self,
        chunks: list[bytes]
    ):

        self.chunks = list(chunks)
        self.position = 0
        self.closed = False
        self.reading = threading.Event()
        self.closed_during_read = False

    def read(
        self,
        chunk_size,
        exception_on_overflow=False
    ):

        self.reading.set()

        try:

            if self.position < len(self.chunks):

                data = self.chunks[self.position]

            else:

                time.sleep(
                    0.01
                )

                data = make_chunk(
                    self.position
                )

            self.position += 1

            return data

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
        stream=None,
        devices=None
    ):

        self.stream = stream
        self.devices = DEVICES if devices is None else devices
        self.open_kwargs = None
        self.terminated = False

    def get_device_count(
        self
    ):

        return len(
            self.devices
        )

    def get_device_info_by_index(
        self,
        index
    ):

        return dict(
            self.devices[index],
            index=index
        )

    def open(
        self,
        **kwargs
    ):

        self.open_kwargs = kwargs

        return self.stream

    def terminate(
        self
    ):

        self.terminated = True


def make_service(
    stream=None,
    devices=None
) -> tuple[MicrophoneStream, FakePyAudio]:

    fake_audio = FakePyAudio(
        stream=stream,
        devices=devices
    )

    service = MicrophoneStream(
        pyaudio_factory=lambda: fake_audio
    )

    service.sample_rate = SAMPLE_RATE
    service.chunk_size = CHUNK_SIZE
    service.channels = 1
    service.chunk_seconds = CHUNK_SIZE / SAMPLE_RATE
    service.warmup_discard_seconds = 3.0
    service.warmup_max_extra_seconds = 2.0
    service.warmup_dc_threshold = 1500
    service.input_device_name = "default"

    return service, fake_audio


async def first_delivered_index(
    chunks: list[bytes]
) -> tuple[int, MicrophoneStream, FakePyAudio]:

    stream = FakeStream(
        chunks
    )

    service, fake_audio = make_service(
        stream=stream
    )

    subscription = service.subscribe(
        "test"
    )

    task = asyncio.create_task(
        service.start()
    )

    chunk = await subscription.read(
        timeout=5.0
    )

    task.cancel()

    try:
        await task

    except asyncio.CancelledError:
        pass

    if chunk is None:
        raise AssertionError(
            "Nenhum chunk entregue após o warmup"
        )

    if not stream.closed or stream.closed_during_read:
        raise AssertionError(
            "Stream deveria fechar após a leitura terminar"
        )

    if not fake_audio.terminated:
        raise AssertionError(
            "PyAudio deveria ser encerrado no shutdown"
        )

    return chunk_index(chunk.raw), service, fake_audio


async def test_warmup() -> None:

    print(
        "\n[TEST] Warmup: descarta 3s após abrir o stream"
    )

    # 0,128s por chunk: o índice 24 é o 1º que começa após 3,0s.
    stable = [
        make_chunk(i)
        for i in range(40)
    ]

    index, service, fake_audio = await first_delivered_index(
        stable
    )

    print(
        f"[TEST] primeiro chunk entregue: {index} "
        f"(descartados={service.discarded_warmup_chunks})"
    )

    if index != 24:
        raise AssertionError(
            f"Esperado primeiro chunk 24, veio {index}"
        )

    if fake_audio.open_kwargs.get("input_device_index") != 3:
        raise AssertionError(
            f"Dispositivo 'default' deveria ser o índice 3: "
            f"{fake_audio.open_kwargs}"
        )

    print(
        "\n[TEST] Warmup estendido enquanto há DC/saturação"
    )

    # Saturação, depois DC decaindo; estável a partir do 27.
    transient = []

    for i in range(60):

        if i < 3:
            transient.append(make_chunk(i, dc=32767, amplitude=0))

        elif i < 27:
            transient.append(make_chunk(i, dc=20000 * 0.85 ** (i - 3) + 1600))

        else:
            transient.append(make_chunk(i))

    index, service, _ = await first_delivered_index(
        transient
    )

    print(
        f"[TEST] primeiro chunk entregue: {index}"
    )

    if index != 27:
        raise AssertionError(
            f"Esperado primeiro chunk 27, veio {index}"
        )

    print(
        "\n[TEST] Warmup estendido tem limite (3s + 2s)"
    )

    forever_dc = [
        make_chunk(i, dc=5000)
        for i in range(60)
    ]

    index, _, _ = await first_delivered_index(
        forever_dc
    )

    print(
        f"[TEST] primeiro chunk entregue: {index}"
    )

    # 0,128s por chunk: o índice 40 é o 1º que começa após 5,0s.
    if index != 40:
        raise AssertionError(
            f"Esperado primeiro chunk 40, veio {index}"
        )


async def test_distribution() -> None:

    print(
        "\n[TEST] Distribuição: inscrições recebem só áudio novo"
    )

    service, _ = make_service()

    service._create_audio()

    # Simula stream já aquecido.
    from cosmo.audio.input.highpass_filter import HighpassFilter

    service._filter = HighpassFilter(
        120,
        SAMPLE_RATE,
        CHUNK_SIZE
    )

    service.ready = True

    wakeword = service.subscribe(
        "wakeword"
    )

    for i in range(10):
        service._process_chunk(make_chunk(i))

    if wakeword.pending() != 10:
        raise AssertionError(
            f"Wakeword deveria ter 10 chunks: {wakeword.pending()}"
        )

    # A wake word sai (modo != idle); o stream segue sendo lido.
    wakeword.close()

    for i in range(10, 20):
        service._process_chunk(make_chunk(i))

    capture = service.subscribe(
        "capture"
    )

    if capture.pending() != 0:
        raise AssertionError(
            "Captura nova não deveria receber áudio antigo"
        )

    service._process_chunk(
        make_chunk(20)
    )

    chunk = await capture.read(
        timeout=0.1
    )

    if chunk is None or chunk_index(chunk.raw) != 20:
        raise AssertionError(
            "Captura deveria receber o chunk 20 (o atual)"
        )

    if wakeword.pending() != 0:
        raise AssertionError(
            "Inscrição fechada não deveria receber chunks"
        )

    capture.close()

    print(
        "[TEST] captura recebeu só o chunk atual; wake word fechada não recebeu nada"
    )

    print(
        "\n[TEST] Pré-roll opcional: só os últimos ~0,3s"
    )

    with service.subscribe(
        "capture",
        preroll_seconds=0.3
    ) as preroll:

        indexes = []

        while preroll.pending():

            indexes.append(
                chunk_index((await preroll.read()).raw)
            )

    print(
        f"[TEST] pré-roll: {indexes}"
    )

    if indexes != [19, 20]:
        raise AssertionError(
            f"Pré-roll deveria ser [19, 20]: {indexes}"
        )

    print(
        "\n[TEST] Consumidor atrasado: descarta os mais antigos"
    )

    slow = service.subscribe(
        "slow",
        maxsize=4
    )

    for i in range(21, 31):
        service._process_chunk(make_chunk(i))

    indexes = []

    while slow.pending():

        indexes.append(
            chunk_index((await slow.read()).raw)
        )

    print(
        f"[TEST] fila do atrasado: {indexes} "
        f"(descartados={slow.dropped_chunks})"
    )

    if indexes != [27, 28, 29, 30] or slow.dropped_chunks != 6:
        raise AssertionError(
            "Fila atrasada deveria manter só os 4 mais novos"
        )

    slow.close()

    print(
        "\n[TEST] Gate usa RMS filtrado (60 Hz atenuado)"
    )

    hum = service.subscribe(
        "hum"
    )

    for i in range(31, 47):
        service._process_chunk(make_chunk(i, amplitude=1000.0))

    last = None

    while hum.pending():
        last = await hum.read()

    hum.close()

    print(
        f"[TEST] 60 Hz: RMS bruto={last.rms_raw:.0f} "
        f"filtrado={last.rms_filtered:.0f}"
    )

    if not (last.rms_raw > 600 and last.rms_filtered < 120):
        raise AssertionError(
            "RMS filtrado deveria atenuar o zumbido de 60 Hz"
        )

    if len(last.filtered) != len(last.raw):
        raise AssertionError(
            "Áudio filtrado deveria ter o mesmo tamanho do bruto"
        )


async def test_device_selection() -> None:

    print(
        "\n[TEST] Seleção de dispositivo pelo nome"
    )

    service, _ = make_service()

    service._create_audio()

    service.input_device_name = "pulse"

    if service._select_device_index() != 2:
        raise AssertionError(
            "'pulse' deveria ser o índice 2"
        )

    # HDMI não tem entrada: nunca é escolhido.
    service.input_device_name = "HDMI"

    if service._select_device_index() is not None:
        raise AssertionError(
            "Dispositivo sem entrada não deveria ser escolhido"
        )

    service.input_device_name = "inexistente"

    if service._select_device_index() is not None:
        raise AssertionError(
            "Nome inexistente deveria cair no default do host API"
        )

    print(
        "[TEST] nome exato, sem entrada e inexistente ok"
    )


async def test_adaptive_threshold() -> None:

    print(
        "\n[TEST] Limiar adaptativo (desligado por padrão)"
    )

    service, _ = make_service()

    service.noise_floor = 200.0

    if service.threshold(400) != 400:
        raise AssertionError(
            "Desligado: deveria usar o limiar fixo"
        )

    service.adaptive_threshold = True
    service.adaptive_threshold_factor = 3.0

    if service.threshold(400) != 600:
        raise AssertionError(
            "Ligado: deveria usar ruído x fator quando maior"
        )

    print(
        "[TEST] limiar adaptativo ok"
    )


class LogCapture(logging.Handler):

    """Guarda (nível, mensagem) dos logs do logger 'cosmo'."""

    def __init__(
        self
    ):

        super().__init__(
            logging.DEBUG
        )

        self.records = []

    def emit(
        self,
        record
    ):

        self.records.append(
            (
                record.levelno,
                record.getMessage()
            )
        )

    def __enter__(
        self
    ):

        self._logger = logging.getLogger(
            "cosmo"
        )

        self._previous_level = self._logger.level

        self._logger.setLevel(
            logging.DEBUG
        )

        self._logger.addHandler(
            self
        )

        return self

    def __exit__(
        self,
        *exc_info
    ):

        self._logger.removeHandler(
            self
        )

        self._logger.setLevel(
            self._previous_level
        )

    def messages(
        self,
        contains: str,
        level: int = logging.INFO
    ) -> list[str]:

        return [
            message
            for levelno, message in self.records
            if levelno == level and contains in message
        ]


async def test_noise_summary_log() -> None:

    print(
        "\n[TEST] Resumo do ruído em INFO (10s, depois a cada intervalo)"
    )

    service, _ = make_service()

    from cosmo.audio.input.highpass_filter import HighpassFilter

    service._filter = HighpassFilter(
        120,
        SAMPLE_RATE,
        CHUNK_SIZE
    )

    service.ready = True

    service.noise_log_interval_seconds = 300.0

    with LogCapture() as logs:

        # ~10,2s: a janela de 10s enche e sai o 1º resumo.
        for i in range(80):
            service._process_chunk(make_chunk(i, amplitude=1000.0))

        first = logs.messages("Ruído do microfone")

        # Mais ~10s: dentro do intervalo de 300s, nada novo.
        for i in range(80, 160):
            service._process_chunk(make_chunk(i, amplitude=1000.0))

        within_interval = logs.messages("Ruído do microfone")

        # Intervalo vencido: novo resumo, sobre o áudio do período.
        service._last_noise_log_at -= 301.0

        for i in range(160, 170):
            service._process_chunk(make_chunk(i, amplitude=1000.0))

        second = logs.messages("Ruído do microfone")

    print(
        f"[TEST] resumos: {second}"
    )

    if len(first) != 1 or "p20=" not in first[0] or "p90=" not in first[0]:
        raise AssertionError(
            f"Deveria haver 1 resumo INFO após ~10s: {first}"
        )

    if len(within_interval) != 1:
        raise AssertionError(
            "Dentro do intervalo não deveria logar de novo"
        )

    if len(second) != 2 or "(últimos 11s)" not in second[1]:
        raise AssertionError(
            f"O 2º resumo deveria cobrir ~11s desde o 1º: {second}"
        )


class FailingPyAudio(FakePyAudio):

    def open(
        self,
        **kwargs
    ):

        raise OSError(
            "Invalid input device (simulado)"
        )


async def test_reopen_backoff() -> None:

    print(
        "\n[TEST] Microfone ausente: backoff 2s -> 30s e WARNING espaçado"
    )

    from cosmo.audio.input import microphone_stream as module

    fake_audio = FailingPyAudio()

    service = MicrophoneStream(
        pyaudio_factory=lambda: fake_audio
    )

    delays = []

    warnings_at = []

    for _ in range(7):

        before = service._last_failure_warning_at

        opened = await service._open_stream()

        if opened:
            raise AssertionError(
                "Abertura deveria falhar"
            )

        if service._last_failure_warning_at != before:
            warnings_at.append(service.consecutive_failures)

        delays.append(
            service._reopen_delay()
        )

    print(
        f"[TEST] esperas: {delays}; WARNING nas falhas {warnings_at}"
    )

    if delays != [2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]:
        raise AssertionError(
            f"Backoff inesperado: {delays}"
        )

    if warnings_at != [1]:
        raise AssertionError(
            "Só a primeira falha deveria ser WARNING"
        )

    # Passados ~60s, a próxima falha volta a ser WARNING.
    service._last_failure_warning_at -= (
        module.FAILURE_WARNING_INTERVAL_SECONDS + 1
    )

    before = service._last_failure_warning_at

    await service._open_stream()

    if service._last_failure_warning_at == before:
        raise AssertionError(
            "Após ~60s a falha deveria voltar a ser WARNING"
        )

    if not fake_audio.terminated:
        raise AssertionError(
            "PyAudio deveria ser recriado após falha de abertura"
        )

    print(
        "[TEST] backoff e WARNING espaçado ok"
    )


class StuckOnceStream(FakeStream):

    """
    Entrega chunks normais; a leitura número stuck_at trava por
    stuck_seconds (ex.: driver preso).
    """

    def __init__(
        self,
        stuck_at: int,
        stuck_seconds: float
    ):

        super().__init__(
            []
        )

        self.stuck_at = stuck_at
        self.stuck_seconds = stuck_seconds

    def read(
        self,
        chunk_size,
        exception_on_overflow=False
    ):

        if self.position == self.stuck_at:

            self.reading.set()

            try:

                time.sleep(
                    self.stuck_seconds
                )

            finally:

                self.reading.clear()

        return super().read(
            chunk_size,
            exception_on_overflow
        )


class ErrorOnceStream(FakeStream):

    def __init__(
        self,
        error_at: int
    ):

        super().__init__(
            []
        )

        self.error_at = error_at
        self.failed = False

    def read(
        self,
        chunk_size,
        exception_on_overflow=False
    ):

        if self.position == self.error_at and not self.failed:

            self.failed = True

            raise OSError(
                "Input overflowed (simulado)"
            )

        return super().read(
            chunk_size,
            exception_on_overflow
        )


class MultiStreamPyAudio(FakePyAudio):

    """
    Cada PyAudio criado entrega o próximo stream da lista e
    registra se foi encerrado.
    """

    created = []

    def __init__(
        self,
        streams
    ):

        super().__init__()

        self.streams = streams

        MultiStreamPyAudio.created.append(
            self
        )

    def open(
        self,
        **kwargs
    ):

        self.open_kwargs = kwargs

        return self.streams.pop(0)


async def test_stuck_read_in_use() -> None:

    print(
        "\n[TEST] Leitura travada em uso: abandona, recria PyAudio e volta"
    )

    from cosmo.audio.input import microphone_stream as module

    stuck = StuckOnceStream(
        stuck_at=3,
        stuck_seconds=module.READ_TIMEOUT_SECONDS + 2.5
    )

    healthy = FakeStream(
        []
    )

    streams = [stuck, healthy]

    MultiStreamPyAudio.created = []

    service, _ = make_service()

    service._pyaudio_factory = lambda: MultiStreamPyAudio(streams)

    service.warmup_discard_seconds = 0.0
    service.warmup_max_extra_seconds = 0.0

    subscription = service.subscribe(
        "test"
    )

    task = asyncio.create_task(
        service.start()
    )

    started_at = time.perf_counter()

    received_from_healthy = False

    while time.perf_counter() - started_at < 12:

        chunk = await subscription.read(
            timeout=1.0
        )

        if chunk is not None and service.stream is healthy:

            received_from_healthy = True

            break

    elapsed = time.perf_counter() - started_at

    first_audio = MultiStreamPyAudio.created[0]

    print(
        f"[TEST] recuperado={received_from_healthy} em {elapsed:.1f}s; "
        f"PyAudio criados={len(MultiStreamPyAudio.created)}; "
        f"falhas={service.consecutive_failures}; "
        f"abandonados pendentes={service.abandoned_pending}"
    )

    if not received_from_healthy:
        raise AssertionError(
            "Serviço deveria voltar a entregar áudio de um stream novo"
        )

    if len(MultiStreamPyAudio.created) != 2:
        raise AssertionError(
            "Deveria criar um PyAudio novo após abandonar o stream"
        )

    if stuck.closed or first_audio.terminated:
        raise AssertionError(
            "Stream travado não deveria ser fechado com a leitura presa"
        )

    # A leitura presa retorna: stream e PyAudio antigos são liberados.
    for _ in range(60):

        if stuck.closed and first_audio.terminated:
            break

        await asyncio.sleep(
            0.1
        )

    print(
        f"[TEST] após a leitura presa voltar: fechado={stuck.closed}, "
        f"PyAudio antigo encerrado={first_audio.terminated}, "
        f"fechado_durante_read={stuck.closed_during_read}"
    )

    if not (stuck.closed and first_audio.terminated):
        raise AssertionError(
            "Stream/PyAudio abandonados deveriam ser liberados"
        )

    if stuck.closed_during_read or service.abandoned_pending != 0:
        raise AssertionError(
            "Liberação do abandonado não pode ocorrer durante o read"
        )

    task.cancel()

    try:
        await task

    except asyncio.CancelledError:
        pass


async def test_read_error_recreates_audio() -> None:

    print(
        "\n[TEST] Erro de leitura: fecha, recria PyAudio e reabre"
    )

    failing = ErrorOnceStream(
        error_at=2
    )

    healthy = FakeStream(
        []
    )

    streams = [failing, healthy]

    MultiStreamPyAudio.created = []

    service, _ = make_service()

    service._pyaudio_factory = lambda: MultiStreamPyAudio(streams)

    service.warmup_discard_seconds = 0.0
    service.warmup_max_extra_seconds = 0.0

    task = asyncio.create_task(
        service.start()
    )

    for _ in range(80):

        if service.stream is healthy:
            break

        await asyncio.sleep(
            0.1
        )

    created = MultiStreamPyAudio.created

    print(
        f"[TEST] reaberto={service.stream is healthy}; "
        f"PyAudio criados={len(created)}; "
        f"1º encerrado={created[0].terminated}; "
        f"stream com erro fechado={failing.closed}"
    )

    task.cancel()

    try:
        await task

    except asyncio.CancelledError:
        pass

    if not (
        len(created) == 2
        and created[0].terminated
        and failing.closed
    ):
        raise AssertionError(
            "Após erro de leitura o PyAudio deveria ser recriado"
        )


async def test_invalid_filter_config() -> None:

    print(
        "\n[TEST] Config inválida do passa-alta falha com mensagem clara"
    )

    from cosmo.core.config.settings_manager import config

    audio_config = config.data["audio"]

    original = dict(
        audio_config
    )

    try:

        for key, value in (
            ("highpass_order", 3),
            ("highpass_hz", 9000),
        ):

            audio_config.update(
                original
            )

            audio_config[key] = value

            try:

                MicrophoneStream()

            except RuntimeError as error:

                print(
                    f"[TEST] {key}={value}: {error}"
                )

                continue

            raise AssertionError(
                f"{key}={value} deveria ser recusado"
            )

    finally:

        audio_config.clear()

        audio_config.update(
            original
        )


async def main():

    await test_warmup()

    await test_reopen_backoff()

    await test_stuck_read_in_use()

    await test_read_error_recreates_audio()

    await test_invalid_filter_config()

    await test_distribution()

    await test_device_selection()

    await test_adaptive_threshold()

    await test_noise_summary_log()

    print(
        "\n[TEST] Serviço de microfone validado."
    )


if __name__ == "__main__":

    asyncio.run(
        main()
    )
