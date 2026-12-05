"""
Fonte única de microfone do Cosmo.

Abre UM stream PyAudio na inicialização e o mantém aberto: o
codec/PulseAudio não esfria entre usos, então o transiente de
abertura (saturação + DC decaindo por ~2,5s) só acontece na
abertura, e é descartado pelo warmup.

Uma task lê o stream (stream.read no executor), aplica o
passa-alta (remove o zumbido de 60 Hz) e distribui os chunks
para as inscrições ativas (wake word quando ocioso, captura
quando ouvindo). Consumidores não abrem streams próprios.

Uma inscrição só recebe áudio lido depois de criada (mais um
pré-roll opcional), então nunca recebe buffer antigo.
"""

import asyncio
import collections
import concurrent.futures
import functools
import time

from dataclasses import dataclass

import numpy as np
import pyaudio

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.audio.input.highpass_filter import (
    HighpassFilter,
    rms,
    to_int16_bytes
)


# Tempo máximo esperando uma leitura em andamento (thread)
# terminar antes de fechar o stream. Um chunk dura ~0,13s.
PENDING_READ_TIMEOUT = 2.0

# Leitura em uso que não retorna neste tempo é tratada como
# falha: o stream é abandonado (sem fechar) e o PyAudio recriado.
READ_TIMEOUT_SECONDS = 2.0

# Espera entre tentativas de (re)abrir o microfone: backoff
# exponencial de REOPEN_DELAY_SECONDS até REOPEN_MAX_DELAY_SECONDS.
REOPEN_DELAY_SECONDS = 2.0
REOPEN_MAX_DELAY_SECONDS = 30.0

# Falhas seguidas do microfone: WARNING na primeira e depois no
# máximo uma vez a cada este intervalo (as demais em DEBUG).
FAILURE_WARNING_INTERVAL_SECONDS = 60.0

# Amostra considerada saturada no warmup.
SATURATION_LEVEL = 32000


def _consume_read_result(
    future
) -> None:

    # Evita "Future exception was never retrieved" quando a task
    # que aguardava a leitura foi cancelada.
    if not future.cancelled():
        future.exception()


def _audio_setting(
    key: str,
    default
):

    value = config.get(
        "audio",
        key
    )

    return default if value is None else value


@dataclass(slots=True)
class AudioChunk:

    # PCM int16 mono, sem filtro.
    raw: bytes

    # PCM int16 mono após o passa-alta.
    filtered: bytes

    rms_raw: float

    rms_filtered: float

    # time.monotonic() quando a leitura retornou.
    captured_at: float


class MicrophoneSubscription:

    """
    Fila de chunks de um consumidor. Se o consumidor atrasar,
    descarta os chunks mais antigos (nunca acumula áudio velho).
    """

    def __init__(
        self,
        service,
        name: str,
        maxsize: int
    ):

        self.service = service

        self.name = name

        self.dropped_chunks = 0

        self.closed = False

        self._queue = asyncio.Queue(
            maxsize=max(
                1,
                maxsize
            )
        )

    def _put(
        self,
        chunk: AudioChunk
    ) -> None:

        if self._queue.full():

            self._queue.get_nowait()

            self.dropped_chunks += 1

        self._queue.put_nowait(
            chunk
        )

    def pending(
        self
    ) -> int:

        return self._queue.qsize()

    def clear(
        self
    ) -> int:

        cleared = 0

        while not self._queue.empty():

            self._queue.get_nowait()

            cleared += 1

        return cleared

    async def read(
        self,
        timeout: float | None = None
    ) -> AudioChunk | None:

        """
        Próximo chunk, ou None se não chegar em timeout segundos
        (ex.: microfone em warmup ou reabrindo).
        """

        if timeout is None:

            return await self._queue.get()

        try:

            return await asyncio.wait_for(
                self._queue.get(),
                timeout=timeout
            )

        except TimeoutError:

            return None

    def close(
        self
    ) -> None:

        self.service.unsubscribe(
            self
        )

    def __enter__(
        self
    ):

        return self

    def __exit__(
        self,
        *exc_info
    ) -> None:

        self.close()


class MicrophoneStream:

    def __init__(
        self,
        pyaudio_factory=None
    ):

        self.sample_rate = config.get(
            "audio",
            "sample_rate"
        )

        self.chunk_size = config.get(
            "audio",
            "chunk_size"
        )

        self.channels = config.get(
            "audio",
            "channels"
        )

        required_settings = {
            "audio.sample_rate": self.sample_rate,
            "audio.chunk_size": self.chunk_size,
            "audio.channels": self.channels,
        }

        missing_settings = [
            key
            for key, value in required_settings.items()
            if value is None
        ]

        if missing_settings:

            raise RuntimeError(
                "Configurações obrigatórias ausentes para MicrophoneStream: "
                + ", ".join(
                    missing_settings
                )
            )

        self.input_device_name = str(
            _audio_setting(
                "input_device_name",
                "default"
            )
        )

        self.warmup_discard_seconds = float(
            _audio_setting(
                "warmup_discard_seconds",
                3.0
            )
        )

        # Depois do warmup fixo, continua descartando enquanto o
        # chunk estiver saturado ou com DC alto (até este limite).
        self.warmup_max_extra_seconds = float(
            _audio_setting(
                "warmup_max_extra_seconds",
                2.0
            )
        )

        self.warmup_dc_threshold = float(
            _audio_setting(
                "warmup_dc_threshold",
                1500
            )
        )

        self.highpass_hz = float(
            _audio_setting(
                "highpass_hz",
                120
            )
        )

        self.highpass_order = int(
            _audio_setting(
                "highpass_order",
                4
            )
        )

        if self.highpass_order < 2 or self.highpass_order % 2:

            raise RuntimeError(
                f"Configuração inválida: audio.highpass_order="
                f"{self.highpass_order} (use um número par >= 2, ex.: 4)"
            )

        if not 0 < self.highpass_hz < self.sample_rate / 2:

            raise RuntimeError(
                f"Configuração inválida: audio.highpass_hz="
                f"{self.highpass_hz:g} (deve ficar entre 0 e "
                f"{self.sample_rate / 2:g} Hz, a metade de audio.sample_rate)"
            )

        # Resumo INFO do ruído a cada N segundos (<= 0 desliga).
        self.noise_log_interval_seconds = float(
            _audio_setting(
                "noise_log_interval_seconds",
                300
            )
        )

        self.adaptive_threshold = (
            _audio_setting(
                "adaptive_threshold",
                False
            )
            is True
        )

        self.adaptive_threshold_factor = float(
            _audio_setting(
                "adaptive_threshold_factor",
                3.0
            )
        )

        self.chunk_seconds = (
            self.chunk_size / self.sample_rate
        )

        # Fila de cada consumidor: ~4s de áudio no máximo.
        self.subscriber_queue_chunks = max(
            1,
            round(4.0 / self.chunk_seconds)
        )

        # Chunks recentes para pré-roll (~1s).
        self._recent_chunks = collections.deque(
            maxlen=max(
                1,
                round(1.0 / self.chunk_seconds)
            )
        )

        # RMS filtrado dos últimos ~10s (ruído de fundo).
        self._noise_window = collections.deque(
            maxlen=max(
                1,
                round(10.0 / self.chunk_seconds)
            )
        )

        self._raw_noise_window = collections.deque(
            maxlen=self._noise_window.maxlen
        )

        # RMS filtrado desde o último resumo do ruído (até 1h).
        self._noise_log_window = collections.deque(
            maxlen=max(
                1,
                round(
                    min(
                        max(self.noise_log_interval_seconds, 10.0),
                        3600.0
                    )
                    / self.chunk_seconds
                )
            )
        )

        # Estimativa do ruído de fundo (percentil 20 do RMS
        # filtrado na janela). None até haver dados.
        self.noise_floor = None

        self._pyaudio_factory = pyaudio_factory

        self.audio = None

        self.stream = None

        self.device_index = None

        self.running = False

        self.ready = False

        self._lock = asyncio.Lock()

        # Leitura em andamento no executor (stream.read em thread).
        self._read_future = None

        # Streams abandonados com leitura/abertura travada: são
        # liberados (close + terminate) quando a thread retornar.
        self.abandoned_pending = 0

        # Executor dedicado às leituras (1 thread): não disputa o
        # executor padrão e é trocado se uma leitura travar.
        self._read_executor = None

        self._subscribers = set()

        self._filter = None

        self._samples_since_open = 0

        self._chunks_since_noise_update = 0

        # None: o 1º resumo sai quando a janela de ~10s encher.
        self._last_noise_log_at = None

        self.discarded_warmup_chunks = 0

        # Falhas seguidas (abrir/ler) desde o último chunk bom.
        self.consecutive_failures = 0

        self._last_failure_warning_at = None

        # Evita repetir o WARNING de dispositivo não encontrado a
        # cada tentativa de reabertura.
        self._device_missing_warned = False

    # =========================
    # INSCRIÇÕES
    # =========================

    def subscribe(
        self,
        name: str,
        preroll_seconds: float = 0.0,
        maxsize: int | None = None
    ) -> MicrophoneSubscription:

        """
        Cria uma inscrição que recebe só o áudio de agora em
        diante (mais até preroll_seconds de áudio recente).
        """

        subscription = MicrophoneSubscription(
            self,
            name,
            maxsize or self.subscriber_queue_chunks
        )

        if preroll_seconds > 0 and self._recent_chunks:

            preroll_chunks = min(
                len(self._recent_chunks),
                max(
                    1,
                    round(preroll_seconds / self.chunk_seconds)
                )
            )

            for chunk in list(self._recent_chunks)[-preroll_chunks:]:

                subscription._put(
                    chunk
                )

        self._subscribers.add(
            subscription
        )

        logger.debug(
            f"Microfone: inscrição '{name}' criada "
            f"(pré-roll={subscription.pending()} chunk(s))"
        )

        return subscription

    def unsubscribe(
        self,
        subscription: MicrophoneSubscription
    ) -> None:

        if subscription.closed:
            return

        subscription.closed = True

        self._subscribers.discard(
            subscription
        )

        subscription.clear()

        if subscription.dropped_chunks:

            logger.debug(
                f"Microfone: inscrição '{subscription.name}' "
                f"descartou {subscription.dropped_chunks} chunk(s) atrasado(s)"
            )

    def threshold(
        self,
        base_threshold: float
    ) -> float:

        """
        Limiar de energia efetivo: o base, ou ruído de fundo ×
        fator se o limiar adaptativo estiver ligado e for maior.
        """

        if (
            not self.adaptive_threshold
            or self.noise_floor is None
        ):

            return base_threshold

        return max(
            base_threshold,
            self.noise_floor * self.adaptive_threshold_factor
        )

    # =========================
    # CICLO DE VIDA
    # =========================

    async def start(
        self
    ):

        async with self._lock:

            if self.running:

                logger.info(
                    "Microfone já está rodando"
                )

                return

            self.running = True

        logger.info(
            "Iniciando serviço de microfone"
        )

        try:

            while self.running:

                if not self.stream:

                    opened = await self._open_stream()

                    if not opened:

                        await asyncio.sleep(
                            self._reopen_delay()
                        )

                        continue

                audio_data = await self._read_chunk()

                if audio_data is None:

                    # Erro de leitura: reabre com PyAudio novo (e
                    # novo warmup).
                    await self._close_stream(
                        recreate_audio=True
                    )

                    await asyncio.sleep(
                        self._reopen_delay()
                    )

                    continue

                if self.consecutive_failures:

                    logger.info(
                        f"Microfone recuperado após "
                        f"{self.consecutive_failures} falha(s)"
                    )

                    self.consecutive_failures = 0

                    self._last_failure_warning_at = None

                try:

                    self._process_chunk(
                        audio_data
                    )

                except Exception as error:

                    logger.warning(
                        f"Falha ao processar chunk do microfone: {error!r}"
                    )

        finally:

            self.running = False

            await self._close_stream()

            self._terminate_audio()

            if self._read_executor is not None:

                self._read_executor.shutdown(
                    wait=False
                )

                self._read_executor = None

            logger.info(
                "Serviço de microfone offline"
            )

    def _reopen_delay(
        self
    ) -> float:

        """
        Backoff exponencial: 2s, 4s, 8s... até 30s.
        """

        return min(
            REOPEN_DELAY_SECONDS
            * 2 ** max(0, self.consecutive_failures - 1),
            REOPEN_MAX_DELAY_SECONDS
        )

    def _log_failure(
        self,
        message: str
    ) -> None:

        """
        Registra uma falha seguida do microfone. WARNING na
        primeira e no máximo a cada ~60s; as demais em DEBUG.
        """

        self.consecutive_failures += 1

        now = time.monotonic()

        message = (
            f"{message} (falha {self.consecutive_failures}; "
            f"nova tentativa em {self._reopen_delay():.0f}s)"
        )

        if (
            self._last_failure_warning_at is None
            or now - self._last_failure_warning_at
            >= FAILURE_WARNING_INTERVAL_SECONDS
        ):

            self._last_failure_warning_at = now

            logger.warning(
                message
            )

            return

        logger.debug(
            message
        )

    async def stop(
        self
    ):

        self.running = False

        await self._close_stream()

    async def shutdown(
        self
    ):

        await self.stop()

        self._terminate_audio()

    # =========================
    # PROCESSAMENTO
    # =========================

    def _process_chunk(
        self,
        audio_data: bytes
    ) -> None:

        samples = np.frombuffer(
            audio_data,
            dtype="<i2"
        )

        if self.channels > 1:

            # Downmix para mono (Vosk e gate esperam mono).
            usable = len(samples) - len(samples) % self.channels

            samples = samples[:usable].reshape(
                -1,
                self.channels
            ).mean(
                axis=1
            ).astype(
                "<i2"
            )

            audio_data = samples.tobytes()

        # O filtro roda também no warmup para o estado assentar.
        filtered = self._filter.process(
            samples
        )

        self._samples_since_open += len(samples)

        if not self.ready:

            if not self._warmup_finished(
                samples
            ):

                self.discarded_warmup_chunks += 1

                return

            self.ready = True

            logger.info(
                f"Microfone pronto: warmup descartou "
                f"{self.discarded_warmup_chunks} chunk(s) "
                f"(~{self.discarded_warmup_chunks * self.chunk_seconds:.1f}s)"
            )

        chunk = AudioChunk(
            raw=audio_data,
            filtered=to_int16_bytes(
                filtered
            ),
            rms_raw=rms(
                samples
            ),
            rms_filtered=rms(
                filtered
            ),
            captured_at=time.monotonic()
        )

        self._update_noise_stats(
            chunk
        )

        self._recent_chunks.append(
            chunk
        )

        for subscription in tuple(self._subscribers):

            subscription._put(
                chunk
            )

    def _warmup_finished(
        self,
        samples: np.ndarray
    ) -> bool:

        # Início deste chunk, em segundos desde a abertura: só
        # entrega áudio gravado depois do período de warmup.
        elapsed_seconds = (
            (self._samples_since_open - len(samples))
            / self.sample_rate
        )

        if elapsed_seconds < self.warmup_discard_seconds:
            return False

        if (
            elapsed_seconds
            >= self.warmup_discard_seconds + self.warmup_max_extra_seconds
        ):
            return True

        peak = int(
            np.max(
                np.abs(
                    samples.astype(np.int32)
                )
            )
        ) if len(samples) else 0

        dc = abs(
            float(
                np.mean(samples)
            )
        ) if len(samples) else 0.0

        return (
            peak < SATURATION_LEVEL
            and dc < self.warmup_dc_threshold
        )

    def _update_noise_stats(
        self,
        chunk: AudioChunk
    ) -> None:

        self._noise_window.append(
            chunk.rms_filtered
        )

        self._raw_noise_window.append(
            chunk.rms_raw
        )

        self._noise_log_window.append(
            chunk.rms_filtered
        )

        self._chunks_since_noise_update += 1

        # Atualiza a estimativa ~1x por segundo.
        if self._chunks_since_noise_update * self.chunk_seconds < 1.0:
            return

        self._chunks_since_noise_update = 0

        filtered_levels = np.fromiter(
            self._noise_window,
            dtype=np.float64
        )

        self.noise_floor = float(
            np.percentile(
                filtered_levels,
                20
            )
        )

        self._maybe_log_noise()

    def _maybe_log_noise(
        self
    ) -> None:

        """
        Resumo INFO do ruído (calibração dos limiares): o 1º quando
        a janela de ~10s enche, depois a cada
        audio.noise_log_interval_seconds, sobre o áudio do período.
        """

        if self.noise_log_interval_seconds <= 0:
            return

        now = time.monotonic()

        if self._last_noise_log_at is None:

            if len(self._noise_window) < self._noise_window.maxlen:
                return

        elif now - self._last_noise_log_at < self.noise_log_interval_seconds:
            return

        self._last_noise_log_at = now

        levels = np.fromiter(
            self._noise_log_window,
            dtype=np.float64
        )

        self._noise_log_window.clear()

        if not len(levels):
            return

        p20, p50, p90 = np.percentile(
            levels,
            [20, 50, 90]
        )

        raw_p50 = float(
            np.percentile(
                np.fromiter(
                    self._raw_noise_window,
                    dtype=np.float64
                ),
                50
            )
        )

        logger.info(
            f"Ruído do microfone (últimos "
            f"{len(levels) * self.chunk_seconds:.0f}s): "
            f"RMS filtrado p20={p20:.0f} p50={p50:.0f} "
            f"p90={p90:.0f} máx={levels.max():.0f} | "
            f"ruído de fundo atual={self.noise_floor:.0f} | "
            f"bruto p50={raw_p50:.0f}"
        )

    # =========================
    # STREAM
    # =========================

    def _create_audio(
        self
    ):

        if self.audio is not None:
            return self.audio

        self.audio = self._new_audio()

        return self.audio

    def _new_audio(
        self
    ):

        factory = self._pyaudio_factory or pyaudio.PyAudio

        return factory()

    def _terminate_audio(
        self
    ) -> None:

        # Instâncias abandonadas (thread presa) não ficam em
        # self.audio; o PortAudio conta as inicializações, então
        # encerrar esta não derruba a abandonada.
        if self.audio is None or self.stream is not None:
            return

        try:

            self.audio.terminate()

        except Exception as error:

            logger.warning(
                f"Falha ao encerrar PyAudio: {error}"
            )

        self.audio = None

    def _select_device_index(
        self,
        audio=None
    ) -> int | None:

        """
        Primeiro dispositivo de entrada cujo nome bate com
        audio.input_device_name (exato, depois por trecho, sem
        diferenciar maiúsculas). None = default do host API.
        """

        audio = audio or self.audio

        devices = []

        try:

            for index in range(audio.get_device_count()):

                info = audio.get_device_info_by_index(
                    index
                )

                if int(info.get("maxInputChannels", 0)) > 0:

                    devices.append(
                        (
                            index,
                            str(info.get("name", ""))
                        )
                    )

        except Exception as error:

            logger.warning(
                f"Falha ao listar dispositivos de áudio: {error}"
            )

            return None

        wanted = self.input_device_name.strip().lower()

        if wanted:

            for index, name in devices:

                if name.lower() == wanted:
                    self._device_missing_warned = False
                    return index

            for index, name in devices:

                if wanted in name.lower():
                    self._device_missing_warned = False
                    return index

        message = (
            f"Dispositivo de entrada '{self.input_device_name}' não "
            f"encontrado; usando o default do host API. Entradas: "
            + "; ".join(
                f"{index}={name}"
                for index, name in devices
            )
        )

        if self._device_missing_warned:

            logger.debug(
                message
            )

        else:

            self._device_missing_warned = True

            logger.warning(
                message
            )

        return None

    def _open_blocking(
        self,
        audio
    ):

        """
        Roda no executor: cria o PyAudio (se preciso), escolhe o
        dispositivo e abre o stream. Não altera o estado do serviço.
        Retorna (audio, índice, stream, erro).
        """

        if audio is None:
            audio = self._new_audio()

        try:

            device_index = self._select_device_index(
                audio
            )

            stream = audio.open(
                format=pyaudio.paInt16,
                channels=self.channels,
                rate=self.sample_rate,
                input=True,
                input_device_index=device_index,
                frames_per_buffer=self.chunk_size
            )

        except Exception as error:

            return audio, None, None, error

        return audio, device_index, stream, None

    async def _open_stream(
        self
    ) -> bool:

        async with self._lock:

            if self.stream:
                return True

            # PyAudio() + enumeração de dispositivos levam ~2s
            # (ALSA/JACK): roda no executor para não travar o loop.
            open_future = asyncio.get_running_loop().run_in_executor(
                None,
                self._open_blocking,
                self.audio
            )

            open_future.add_done_callback(
                _consume_read_result
            )

            try:

                (
                    audio,
                    device_index,
                    stream,
                    error
                ) = await asyncio.shield(
                    open_future
                )

            except asyncio.CancelledError:

                # Cancelado durante a abertura: espera ela terminar
                # para o shutdown fechar o stream criado (nunca
                # encerrar o PyAudio com a thread ainda dentro dele).
                done, _ = await asyncio.wait(
                    {open_future},
                    timeout=PENDING_READ_TIMEOUT
                )

                if open_future not in done:

                    # A thread fica com o PyAudio; libera ao terminar.
                    self.audio = None

                    self.abandoned_pending += 1

                    open_future.add_done_callback(
                        self._release_abandoned_open
                    )

                elif not open_future.exception():

                    (
                        self.audio,
                        self.device_index,
                        self.stream,
                        _
                    ) = open_future.result()

                raise

            except Exception as error:

                # Falha ao criar o PyAudio.
                self._log_failure(
                    f"Falha ao iniciar PyAudio: {error!r}"
                )

                return False

            self.audio = audio

            self.device_index = device_index

            if error is not None or stream is None:

                self._log_failure(
                    f"Falha ao abrir microfone: {error}"
                )

                self.stream = None

                # PyAudio guarda a lista de dispositivos da criação:
                # recria na próxima tentativa (ex.: Pulse reiniciou).
                self._terminate_audio()

                return False

            self.stream = stream

            # Novo stream: novo transiente de abertura.
            self.ready = False

            self._samples_since_open = 0

            self.discarded_warmup_chunks = 0

            self._recent_chunks.clear()

            self._filter = HighpassFilter(
                cutoff_hz=self.highpass_hz,
                sample_rate=self.sample_rate,
                chunk_size=self.chunk_size,
                order=self.highpass_order
            )

            logger.info(
                f"Microfone aberto: dispositivo "
                f"'{self.input_device_name}' (índice "
                f"{self.device_index}), {self.sample_rate} Hz, "
                f"chunk {self.chunk_size}, passa-alta "
                f"{self.highpass_hz:.0f} Hz ordem {self.highpass_order}, "
                f"warmup {self.warmup_discard_seconds:.1f}s"
            )

            return True

    async def _read_chunk(
        self
    ) -> bytes | None:

        if not self.stream:
            return None

        if self._read_executor is None:

            self._read_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="MicrophoneRead"
            )

        read_future = asyncio.get_running_loop().run_in_executor(
            self._read_executor,
            functools.partial(
                self.stream.read,
                self.chunk_size,
                exception_on_overflow=False
            )
        )

        read_future.add_done_callback(
            _consume_read_result
        )

        self._read_future = read_future

        try:

            # shield: se esta task for cancelada (ou o timeout
            # vencer), a future continua pendente até a thread
            # retornar, e o fechamento consegue aguardá-la.
            return await asyncio.wait_for(
                asyncio.shield(
                    read_future
                ),
                timeout=READ_TIMEOUT_SECONDS
            )

        except TimeoutError:

            self._log_failure(
                f"Leitura do microfone não retornou em "
                f"{READ_TIMEOUT_SECONDS:.0f}s; stream abandonado"
            )

            self._abandon_stream()

            return None

        except OSError as error:

            self._log_failure(
                f"Falha ao ler microfone: {error}"
            )

            return None

        except Exception as error:

            self._log_failure(
                f"Erro inesperado ao ler microfone: {error!r}"
            )

            return None

    async def _wait_pending_read(
        self
    ) -> bool:

        """
        Aguarda a leitura em andamento (se houver) retornar.
        Retorna False se ela não terminou em PENDING_READ_TIMEOUT.
        """

        read_future = self._read_future

        if read_future is None or read_future.done():
            return True

        done, _ = await asyncio.wait(
            {read_future},
            timeout=PENDING_READ_TIMEOUT
        )

        return read_future in done

    def _abandon_stream(
        self
    ) -> None:

        """
        Leitura travada: larga o stream e o PyAudio sem fechar
        (fechar durante o read pode derrubar o PortAudio) e troca o
        executor de leitura. Ambos são liberados quando a leitura
        travada retornar. A próxima abertura cria PyAudio novo.
        """

        if self.stream is None:
            return

        stream = self.stream
        audio = self.audio
        read_future = self._read_future

        self.stream = None
        self.audio = None
        self._read_future = None
        self.ready = False

        if self._read_executor is not None:

            self._read_executor.shutdown(
                wait=False
            )

            self._read_executor = None

        self.abandoned_pending += 1

        def release(_future=None):

            self._release_abandoned(
                stream,
                audio
            )

        if read_future is None or read_future.done():

            release()

        else:

            # Callback de future asyncio: roda na thread do loop.
            read_future.add_done_callback(
                release
            )

    def _release_abandoned_open(
        self,
        open_future
    ) -> None:

        if open_future.cancelled() or open_future.exception():

            self.abandoned_pending -= 1

            return

        audio, _, stream, _ = open_future.result()

        self._release_abandoned(
            stream,
            audio
        )

    def _release_abandoned(
        self,
        stream,
        audio
    ) -> None:

        self.abandoned_pending -= 1

        for action, target in (
            ("parar", stream and stream.stop_stream),
            ("fechar", stream and stream.close),
            ("encerrar PyAudio de", audio and audio.terminate),
        ):

            if target is None:
                continue

            try:

                target()

            except Exception as error:

                logger.warning(
                    f"Falha ao {action} stream abandonado do microfone: {error}"
                )

        logger.info(
            "Stream abandonado do microfone liberado"
        )

    async def _close_stream(
        self,
        recreate_audio: bool = False
    ) -> None:

        """
        Fecha o stream só depois de a leitura em andamento
        retornar. Se ela travar, abandona o stream sem fechar
        (fechar durante o read pode derrubar o PortAudio).
        recreate_audio: encerra também o PyAudio (após erro), para
        a próxima abertura reenumerar os dispositivos.
        """

        async with self._lock:

            if not self.stream:
                return

            self.ready = False

            if not await self._wait_pending_read():

                logger.warning(
                    f"Leitura do microfone não retornou em "
                    f"{PENDING_READ_TIMEOUT}s; stream abandonado sem fechar"
                )

                self._abandon_stream()

                return

            if not self.stream:
                # Abandonado pelo timeout de leitura enquanto esperava.
                return

            try:

                self.stream.stop_stream()

            except Exception as error:

                logger.warning(
                    f"Falha ao parar stream do microfone: {error}"
                )

            try:

                self.stream.close()

            except Exception as error:

                logger.warning(
                    f"Falha ao fechar stream do microfone: {error}"
                )

            self.stream = None

            logger.info(
                "Stream do microfone fechado"
            )

            if recreate_audio:

                self._terminate_audio()


microphone_stream = MicrophoneStream()
