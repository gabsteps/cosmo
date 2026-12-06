import asyncio
from pathlib import Path
import shutil
import signal
import sys
import threading
import time
from uuid import uuid4

from cosmo.core.config.settings_manager import config
from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.audio.tts.providers.base_tts_provider import (
    BaseTTSProvider
)

from cosmo.audio.tts.tts_phrases import (
    CACHED_PHRASES,
    LAZY_CACHED_PHRASES
)


BASE_DIR = Path(__file__).resolve().parents[3]


# Códigos de saída de processo filho interrompido por sinal
# (ex.: Ctrl+C no terminal chega também ao aplay/piper).
_INTERRUPT_SIGNALS = (
    signal.SIGINT,
    signal.SIGTERM,
    signal.SIGKILL,
    signal.SIGHUP,
)

_INTERRUPT_STDERR_MARKERS = (
    b"KeyboardInterrupt",
    b"Aborted by signal",
)


class PiperInProcessUnavailable(RuntimeError):
    """Voz Piper não pôde ser carregada no processo."""


def _consume_future_exception(
    future
) -> None:

    # Evita "Future exception was never retrieved" quando quem
    # aguardava a síntese desistiu (timeout/cancelamento).
    if not future.cancelled():
        future.exception()


class PiperTTSProvider(BaseTTSProvider):

    def __init__(self):

        # Lidos por compatibilidade, mas ainda não aplicados na voz
        # (o caminho antigo via CLI também não os aplicava).
        self.speed = config.get(
            "tts",
            "speed"
        )

        self.volume = config.get(
            "tts",
            "volume"
        )

        model_path = config.get(
            "tts",
            "model_path",
            default=None
        )

        if model_path:

            self.model_path = Path(
                model_path
            ).expanduser()

        else:

            self.model_path = (
                BASE_DIR
                / "models"
                / "piper"
                / "piper"
                / "piper-voices"
                / config.get("tts", "language")
                / config.get("tts", "locale")
                / f"{config.get('tts', 'model')}.onnx"
            )

        self.inprocess_enabled = config.get(
            "tts",
            "piper_inprocess",
            default=True
        )

        self.phrase_cache_enabled = config.get(
            "tts",
            "phrase_cache",
            default=True
        )

        self.synthesis_timeout = config.get(
            "tts",
            "synthesis_timeout",
            default=60
        )

        self.playback_timeout = config.get(
            "tts",
            "playback_timeout",
            default=90
        )

        self.output_dir = Path(
            "/tmp"
        )

        self.sample_rate = None

        self._voice = None

        self._inprocess_error = None

        # Carregamento do modelo e síntese rodam em threads.
        self._load_lock = threading.Lock()

        self._synth_lock = threading.Lock()

        # Uma síntese/reprodução por vez no event loop.
        self._speak_lock = asyncio.Lock()

        self._phrase_cache = {}

        self._cacheable_phrases = set(
            CACHED_PHRASES
        ) | set(
            LAZY_CACHED_PHRASES
        )

        self._fallback_mode = None

        self._espeak_provider = None

        # Primeira síntese no processo já concluída com sucesso?
        # (TypeError/AttributeError antes disso = API incompatível)
        self._synthesis_ok = False

        # Síntese que estourou o timeout e ainda segura o
        # _synth_lock na thread: até ela terminar, usa fallback.
        self._stuck_synthesis = None

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    async def warmup(
        self
    ) -> bool:
        """
        Carrega a voz Piper no processo (em thread) e pré-sintetiza
        as frases curtas fixas. Seguro de chamar mais de uma vez.

        Retorna True se a voz ficou disponível no processo.
        """

        if not self.inprocess_enabled:

            self._select_fallback()

            return False

        started_at = time.time()

        try:

            await asyncio.to_thread(
                self._load_voice_sync
            )

        except PiperInProcessUnavailable:

            self._select_fallback()

            return False

        if not self.phrase_cache_enabled:

            return True

        cached_count = 0

        for phrase in CACHED_PHRASES:

            if phrase in self._phrase_cache:

                cached_count += 1

                continue

            try:

                await self.synthesize_pcm(
                    phrase
                )

                cached_count += 1

            except asyncio.CancelledError:

                raise

            except PiperInProcessUnavailable:

                self._select_fallback()

                return False

            except Exception as error:

                logger.warning(
                    f"Falha ao pré-sintetizar frase do cache TTS: {error}"
                )

                break

        cache_bytes = sum(
            len(pcm)
            for pcm in self._phrase_cache.values()
        )

        logger.info(
            f"Warmup TTS concluído em {time.time() - started_at:.2f}s "
            f"({cached_count} frases em cache, {cache_bytes // 1024} KB)"
        )

        return True

    def is_cached(
        self,
        text: str
    ) -> bool:

        """Frase já sintetizada no cache (sai na hora, sem Piper)."""

        return (
            self.phrase_cache_enabled
            and (text or "").strip() in self._phrase_cache
        )

    async def synthesize_pcm(
        self,
        text: str
    ) -> bytes:
        """
        Sintetiza o texto no processo e devolve PCM S16_LE mono
        em self.sample_rate, sem tocar. Usa o cache de frases fixas.

        Levanta PiperInProcessUnavailable se a voz não carregar.
        """

        text = (text or "").strip()

        if not text:

            return b""

        cached_pcm = self._phrase_cache.get(
            text
        )

        if cached_pcm is not None:

            logger.info(
                f"TTS servido do cache ({len(cached_pcm)} bytes)"
            )

            return cached_pcm

        if self._stuck_synthesis is not None:

            raise PiperInProcessUnavailable(
                "síntese anterior ainda presa na thread"
            )

        synth_started_at = time.time()

        synth_future = asyncio.get_running_loop().run_in_executor(
            None,
            self._synthesize_pcm_sync,
            text
        )

        synth_future.add_done_callback(
            _consume_future_exception
        )

        try:

            # shield: no timeout a future segue rastreável até
            # a thread liberar o _synth_lock.
            pcm = await asyncio.wait_for(
                asyncio.shield(
                    synth_future
                ),
                timeout=self.synthesis_timeout
            )

        except TimeoutError:

            self._mark_synthesis_stuck(
                synth_future
            )

            raise RuntimeError(
                "Timeout durante síntese Piper"
            )

        except (TypeError, AttributeError) as error:

            if self._synthesis_ok:
                raise

            # Primeira síntese falhou por API incompatível do
            # piper: desativa o modo no processo de vez.
            self._inprocess_error = error

            logger.warning(
                f"Piper no processo incompatível na primeira síntese "
                f"({type(error).__name__}: {error})"
            )

            raise PiperInProcessUnavailable(
                str(error)
            ) from error

        self._synthesis_ok = True

        logger.info(
            f"Piper finalizado em {time.time() - synth_started_at:.2f}s "
            f"(no processo, {len(pcm)} bytes)"
        )

        if (
            self.phrase_cache_enabled
            and text in self._cacheable_phrases
        ):

            self._phrase_cache[text] = pcm

        return pcm

    def _mark_synthesis_stuck(
        self,
        synth_future
    ) -> None:

        logger.warning(
            f"Síntese Piper excedeu {self.synthesis_timeout}s; "
            f"usando fallback até a thread liberar"
        )

        self._stuck_synthesis = synth_future

        def _release(
            _future
        ):

            if self._stuck_synthesis is synth_future:

                self._stuck_synthesis = None

                logger.info(
                    "Síntese Piper presa terminou; "
                    "modo no processo liberado"
                )

        synth_future.add_done_callback(
            _release
        )

    async def speak(
        self,
        text: str
    ) -> None:

        if not text or not text.strip():

            logger.warning(
                "TTS ignorado: texto vazio"
            )

            return

        text = text.strip()

        async with self._speak_lock:

            started_at = time.time()

            try:

                logger.info(
                    f"TTS iniciado ({len(text)} caracteres)"
                )

                if (
                    not self.inprocess_enabled
                    or self._inprocess_error is not None
                    or self._stuck_synthesis is not None
                ):

                    await self._speak_fallback(
                        text
                    )

                    return

                try:

                    pcm = await self.synthesize_pcm(
                        text
                    )

                except PiperInProcessUnavailable:

                    await self._speak_fallback(
                        text
                    )

                    return

                if not pcm:

                    logger.warning(
                        "TTS ignorado: síntese Piper sem áudio"
                    )

                    return

                await self._play_pcm(
                    pcm
                )

            except asyncio.CancelledError:

                logger.info(
                    "TTS cancelado"
                )

                raise

            finally:

                logger.info(
                    f"TTS encerrado em {time.time() - started_at:.2f}s"
                )

    async def speak_parts(
        self,
        parts
    ) -> None:

        """
        Fala frases que chegam aos poucos (stream do LLM, F1.5): enquanto
        uma toca, a seguinte já é sintetizada. Cada frase manda o seu
        envelope de volume ao rosto.
        """

        iterator = parts.__aiter__()

        async def next_audio():

            try:
                sentence = await iterator.__anext__()

            except StopAsyncIteration:
                return None

            sentence = (sentence or "").strip()

            if (
                not sentence
                or not self.inprocess_enabled
                or self._inprocess_error is not None
                or self._stuck_synthesis is not None
            ):
                return sentence, None

            try:
                return sentence, await self.synthesize_pcm(sentence)

            except PiperInProcessUnavailable:
                return sentence, None

            except RuntimeError as error:

                # Ex.: timeout da síntese desta frase: ela vai pelo
                # fallback e o resto da resposta segue.
                logger.warning(
                    f"Síntese da frase falhou ({error}); usando fallback"
                )

                return sentence, None

        # A 1ª frase já é sintetizada enquanto outra fala (ex.: a
        # interjeição da F3.7) segura o _speak_lock: entra logo depois.
        pending = asyncio.ensure_future(next_audio())

        started_at = time.time()
        count = 0

        try:

            async with self._speak_lock:

                started_at = time.time()

                while True:

                    item = await pending

                    if item is None:
                        break

                    pending = asyncio.ensure_future(next_audio())

                    sentence, pcm = item

                    if not sentence:
                        continue

                    count += 1

                    logger.info(
                        f"TTS frase {count} ({len(sentence)} caracteres)"
                    )

                    if pcm is None:

                        await self._speak_fallback(
                            sentence
                        )

                    elif pcm:

                        await self._play_pcm(
                            pcm
                        )

        except asyncio.CancelledError:

            logger.info(
                "TTS cancelado"
            )

            raise

        finally:

            if not pending.done():

                pending.cancel()

                try:
                    await pending

                except BaseException:
                    pass

            else:
                _consume_future_exception(pending)

            logger.info(
                f"TTS em partes encerrado em "
                f"{time.time() - started_at:.2f}s ({count} frase(s))"
            )

    # ------------------------------------------------------------------
    # Voz no processo
    # ------------------------------------------------------------------

    def _load_voice_sync(
        self
    ):

        with self._load_lock:

            if self._voice is not None:

                return self._voice

            if self._inprocess_error is not None:

                raise PiperInProcessUnavailable(
                    str(self._inprocess_error)
                )

            load_started_at = time.time()

            try:

                if not self.model_path.exists():

                    raise FileNotFoundError(
                        f"Modelo Piper não encontrado: {self.model_path}"
                    )

                from piper import PiperVoice

                voice = PiperVoice.load(
                    self.model_path,
                    config_path=f"{self.model_path}.json"
                )

            except Exception as error:

                self._inprocess_error = error

                raise PiperInProcessUnavailable(
                    str(error)
                ) from error

            self.sample_rate = int(
                voice.config.sample_rate
            )

            self._voice = voice

            logger.info(
                f"Voz Piper carregada no processo em "
                f"{time.time() - load_started_at:.2f}s "
                f"(sample_rate={self.sample_rate})"
            )

            return voice

    def _synthesize_pcm_sync(
        self,
        text: str
    ) -> bytes:

        voice = self._load_voice_sync()

        # Mesmo recorte do CLI: uma síntese por linha não vazia.
        lines = [
            line.strip()
            for line in text.splitlines()
            if line.strip()
        ]

        chunks = []

        with self._synth_lock:

            for line in lines:

                for audio_chunk in voice.synthesize(line):

                    chunks.append(
                        audio_chunk.audio_int16_bytes
                    )

        return b"".join(
            chunks
        )

    async def _play_pcm(
        self,
        pcm: bytes
    ) -> None:

        logger.info(
            f"Playback iniciado ({len(pcm)} bytes PCM via stdin)"
        )

        playback_started_at = time.time()

        # Rosto na tela (F3.12): boca e olhos seguem o volume da fala.
        from cosmo.interfaces.face.face_controller import (
            face_controller
        )

        face_controller.speech_started(
            pcm,
            self.sample_rate
        )

        try:

            played = await self._run_aplay(
                [
                    "aplay",
                    "-q",
                    "-r",
                    str(self.sample_rate),
                    "-f",
                    "S16_LE",
                    "-c",
                    "1",
                    "-t",
                    "raw",
                    "-"
                ],
                input_bytes=pcm
            )

        finally:

            face_controller.speech_stopped()

        if played:

            logger.info(
                f"Playback finalizado em {time.time() - playback_started_at:.2f}s"
            )

    # ------------------------------------------------------------------
    # Processos externos (aplay / piper CLI)
    # ------------------------------------------------------------------

    async def _run_aplay(
        self,
        command: list,
        input_bytes: bytes = None
    ) -> bool:
        """
        Executa o aplay. Retorna False se ele foi interrompido por
        sinal externo (ex.: Ctrl+C), True se tocou até o fim.
        """

        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=(
                asyncio.subprocess.PIPE
                if input_bytes is not None
                else asyncio.subprocess.DEVNULL
            ),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE
        )

        try:

            _, stderr = await asyncio.wait_for(
                process.communicate(
                    input=input_bytes
                ),
                timeout=self.playback_timeout
            )

        except TimeoutError:

            await self._kill_process(
                process
            )

            raise RuntimeError(
                "Timeout durante playback do áudio"
            )

        except asyncio.CancelledError:

            await self._kill_process(
                process
            )

            logger.info(
                "Playback cancelado: aplay encerrado"
            )

            raise

        if self._was_interrupted(
            process.returncode,
            stderr
        ):

            logger.warning(
                f"Playback interrompido por sinal (aplay código {process.returncode})"
            )

            return False

        if process.returncode != 0:

            stderr_text = (stderr or b"").decode(
                "utf-8",
                errors="ignore"
            ).strip()

            raise RuntimeError(
                f"aplay falhou: {stderr_text}"
            )

        return True

    async def _kill_process(
        self,
        process
    ) -> None:

        if process.returncode is not None:

            return

        try:

            process.kill()

        except ProcessLookupError:

            return

        try:

            await asyncio.wait_for(
                process.wait(),
                timeout=2
            )

        except TimeoutError:

            logger.warning(
                f"Processo {process.pid} não encerrou após kill"
            )

    def _was_interrupted(
        self,
        returncode,
        stderr
    ) -> bool:

        if returncode is None or returncode == 0:

            return False

        if returncode < 0 and -returncode in _INTERRUPT_SIGNALS:

            return True

        if returncode in (130, 143):

            return True

        return any(
            marker in (stderr or b"")
            for marker in _INTERRUPT_STDERR_MARKERS
        )

    # ------------------------------------------------------------------
    # Fallback
    # ------------------------------------------------------------------

    def _select_fallback(
        self
    ) -> str:

        if self._fallback_mode is not None:

            return self._fallback_mode

        if (
            self.model_path.exists()
            and self._resolve_piper_cli()
        ):

            self._fallback_mode = "cli"

        else:

            self._fallback_mode = "espeak"

        if not self.inprocess_enabled:

            logger.info(
                f"Piper no processo desativado (tts.piper_inprocess); "
                f"usando {self._fallback_mode}"
            )

        else:

            logger.warning(
                f"Piper no processo indisponível ({self._inprocess_error}); "
                f"usando fallback: {self._fallback_mode}"
            )

        return self._fallback_mode

    async def _speak_fallback(
        self,
        text: str
    ) -> None:

        mode = self._select_fallback()

        if mode == "cli":

            await self._speak_via_cli(
                text
            )

            return

        if self._espeak_provider is None:

            from cosmo.audio.tts.providers.espeak_tts_provider import (
                EspeakTTSProvider
            )

            self._espeak_provider = EspeakTTSProvider()

        await self._espeak_provider.speak(
            text
        )

    def _resolve_piper_cli(
        self
    ):

        found = shutil.which(
            "piper"
        )

        if found:

            return found

        # Processo rodando pelo python do venv sem o venv ativado.
        venv_piper = Path(
            sys.executable
        ).with_name(
            "piper"
        )

        if venv_piper.exists():

            return str(venv_piper)

        return None

    async def _speak_via_cli(
        self,
        text: str
    ) -> None:
        """
        Caminho antigo: sobe o CLI piper a cada fala (recarrega o
        modelo ONNX) e toca o WAV gerado. Mantido só como fallback.
        """

        output_file = (
            self.output_dir /
            f"cosmo_tts_{uuid4().hex}.wav"
        )

        try:

            if not self.model_path.exists():

                raise FileNotFoundError(
                    f"Modelo Piper não encontrado: {self.model_path}"
                )

            command = [
                self._resolve_piper_cli() or "piper",
                "--model",
                str(self.model_path),
                "--output_file",
                str(output_file)
            ]

            synth_started_at = time.time()

            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            try:

                _, stderr = await asyncio.wait_for(
                    process.communicate(
                        input=text.encode("utf-8")
                    ),
                    timeout=self.synthesis_timeout
                )

            except TimeoutError:

                await self._kill_process(
                    process
                )

                raise RuntimeError(
                    "Timeout durante síntese Piper"
                )

            except asyncio.CancelledError:

                await self._kill_process(
                    process
                )

                logger.info(
                    "Síntese Piper (CLI) cancelada"
                )

                raise

            logger.info(
                f"Piper finalizado em {time.time() - synth_started_at:.2f}s (CLI)"
            )

            if self._was_interrupted(
                process.returncode,
                stderr
            ):

                logger.warning(
                    f"Piper (CLI) interrompido por sinal (código {process.returncode})"
                )

                return

            if process.returncode != 0:

                error_text = stderr.decode(
                    "utf-8",
                    errors="ignore"
                ).strip()

                raise RuntimeError(
                    f"Piper falhou: {error_text}"
                )

            if (
                not output_file.exists() or
                output_file.stat().st_size < 1000
            ):

                raise RuntimeError(
                    f"Arquivo TTS inválido: {output_file}"
                )

            file_size = output_file.stat().st_size

            logger.info(
                f"Arquivo TTS gerado: {output_file} ({file_size} bytes)"
            )

            playback_started_at = time.time()

            played = await self._run_aplay(
                [
                    "aplay",
                    "-q",
                    str(output_file)
                ]
            )

            if played:

                logger.info(
                    f"Playback finalizado em {time.time() - playback_started_at:.2f}s"
                )

        finally:

            try:

                if output_file.exists():

                    output_file.unlink()

            except Exception as error:

                logger.warning(
                    f"Falha ao remover TTS temporário: {error}"
                )
