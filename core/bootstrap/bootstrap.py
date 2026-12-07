import asyncio
import os
import threading
from pathlib import Path
from dotenv import load_dotenv

# .env fica na raiz do pacote (ex.: ~/zenith/cosmo/.env).
# Caminho explícito: não depende do diretório de trabalho
# (systemd usa WorkingDirectory=~/zenith).
ENV_PATH = (
    Path(__file__)
    .resolve()
    .parents[2]
    / ".env"
)

if ENV_PATH.exists():
    load_dotenv(ENV_PATH)
else:
    load_dotenv()

from cosmo.core.logger.logger_manager import (
    logger,
    shutdown_logging
)

from cosmo.core.bootstrap.lifecycle import (
    lifecycle
)

from cosmo.core.events.event_bus import (
    event_bus
)

from cosmo.core.events.event_types import (
    SYSTEM_STARTED,
    SYSTEM_SHUTDOWN
)

from cosmo.core.runtime.async_runtime import (
    async_runtime
)

from cosmo.core.runtime.runtime_manager import (
    runtime_manager
)

from cosmo.audio.input.microphone_stream import (
    microphone_stream
)

from cosmo.audio.wakeword.wakeword_manager import (
    wakeword_manager
)

from cosmo.core.config.settings_manager import (
    config
)
# =========================
# IMPORTAR LISTENERS
# =========================

from cosmo.core.events.listeners import (
    vision_listener,
    system_listener,
    conversation_listener,
    system_async_listener,
    wakeword_listener,
    stt_listener,
    transcript_listener,
    tts_listener
)


from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.interfaces.webui.webui_server import (
    webui_server
)

from cosmo.core.events.listeners import (
    system_control_listener
)

from cosmo.vision.vision_auto_capture import (
    vision_auto_capture
)

from cosmo.core.maintenance.db_maintenance import (
    db_maintenance
)

from cosmo.audio.tts.tts_manager import (
    tts_manager
)

from cosmo.interfaces.face.face_controller import (
    face_controller
)

from cosmo.cognition.behavior.behavior_engine import (
    behavior_engine
)

from cosmo.cognition.personality.evolution import (
    personality_evolution
)

WEBUI_STOP_TIMEOUT = 5.0

# Prazo total do desligamento antes de forçar a saída
# (menor que o TimeoutStopSec=20 do systemd).
DEFAULT_SHUTDOWN_WATCHDOG_SECONDS = 15.0

def _log_critical_task_end(
    task: asyncio.Task
) -> None:

    """
    Task crítica (microfone, wake word) que morre com exceção
    deixa o Cosmo surdo: registra em ERROR. Cancelamento
    (shutdown) não é erro.
    """

    if task.cancelled():
        return

    error = task.exception()

    if error is None:
        return

    logger.error(
        f"Task crítica {task.get_name()} terminou com erro: {error!r}",
        exc_info=error
    )


class Bootstrap:

    def __init__(self):

        self.shutdown_started = False

        self._shutdown_task = None

        # Código de saída do processo após o shutdown
        # (ex.: reinício via systemd usa código != 0).
        self.exit_code = 0

        self._watchdog = None

        # Acorda o _main_loop assim que o shutdown começa.
        self._stop_event = None

    async def start(self):

        logger.info(
            "Inicializando Zenith Cosmo 42"
        )

        # =========================
        # LIFECYCLE
        # =========================

        lifecycle.start()

        # =========================
        # ROSTO NA TELA (F3.12)
        # =========================
        # Processo filho; sem tela/permissão vira só um WARNING.

        try:

            face_controller.start()

        except Exception as error:

            logger.warning(
                f"Rosto indisponível: {error}"
            )

        # =========================
        # TTS WARMUP
        # =========================
        # Task rastreada: carrega a voz em segundo plano
        # sem atrasar a wake word e é cancelada no shutdown.

        async_runtime.create_task(
            self._tts_warmup(),
            name="TTSWarmup"
        )

        # =========================
        # LLM WARMUP
        # =========================
        # Descoberta de modelos grátis (OpenRouter) em segundo
        # plano: a primeira pergunta não espera a lista.

        async_runtime.create_task(
            self._llm_warmup(),
            name="LLMWarmup"
        )

        # =========================
        # CLIMA (F3.4)
        # =========================
        # Open-Meteo em segundo plano: a 1ª conversa já tem o clima.
        # Falhou: só fica fora do prompt.

        async_runtime.create_task(
            self._weather_warmup(),
            name="WeatherWarmup"
        )

        # =========================
        # EVENTO DE STARTUP
        # =========================

        event_bus.emit(
            SYSTEM_STARTED,
            {
                "system": "Zenith Cosmo 42"
            }
        )

        # =========================
        # EVENTO DE STARTUP ASYNC
        # =========================
        await async_event_bus.emit(
            SYSTEM_STARTED,
            {
                "system": "Zenith Cosmo 42"
            }
        )

        # =========================
        # ASYNC RUNTIME
        # =========================

        async_runtime.create_task(
            async_runtime.heartbeat(),
            name="Heartbeat"
        )

        async_runtime.create_task(
            async_event_bus.start(),
            name="AsyncEventBus"
        )

        # =========================
        # MANUTENÇÃO DO BANCO
        # =========================

        async_runtime.create_task(
            db_maintenance.start(),
            name="DBMaintenance"
        )

        # =========================
        # MICROFONE (fonte única)
        # =========================
        # Stream aberto uma vez e mantido; encerrado (sem fechar
        # durante leitura) quando a task é cancelada no shutdown.

        async_runtime.create_task(
            microphone_stream.start(),
            name="MicrophoneStream"
        ).add_done_callback(
            _log_critical_task_end
        )

        # =========================
        # WAKEWORD MANAGER
        # =========================

        async_runtime.create_task(
            wakeword_manager.start(),
            name="WakewordManager"
        ).add_done_callback(
            _log_critical_task_end
        )

        # =========================
        # PERCEPÇÃO SONORA (F4.5)
        # =========================
        # Mesmo stream do microfone; só analisa em idle.

        from cosmo.audio.perception.sound_monitor import (
            sound_monitor
        )

        if sound_monitor.enabled:

            async_runtime.create_task(
                sound_monitor.start(),
                name="SoundMonitor"
            ).add_done_callback(
                _log_critical_task_end
            )
        logger.info(
            "Zenith Cosmo 42 online"
        )

        # =========================
        # COMPORTAMENTO (F2.1)
        # =========================
        # Tick rastreado: cancelado no shutdown (grava os drives).

        if behavior_engine.enabled:

            async_runtime.create_task(
                behavior_engine.run(),
                name="BehaviorEngine"
            )

        # =========================
        # CURIOSIDADE (F3.8)
        # =========================
        # A pergunta da vez se resolve no fim da conversa que ela abriu.

        try:

            from cosmo.cognition.curiosity.curiosity_manager import (
                curiosity_manager
            )

            curiosity_manager.attach()

            from cosmo.cognition.curiosity.curiosity_generator import (
                curiosity_generator
            )

            # Perguntas novas 1x/dia, depois da reflexão das 4h.
            if curiosity_manager.enabled and curiosity_generator.enabled:

                async_runtime.create_task(
                    curiosity_generator.run(),
                    name="CuriosityGenerator"
                )

        except Exception as error:

            logger.warning(
                f"Curiosidade desligada: {error}"
            )

        # =========================
        # INTIMIDADE POR PESSOA (F4 R2)
        # =========================
        # Cada conversa encerrada soma para quem estava na frente.

        try:

            from cosmo.cognition.people.intimacy import intimacy

            if intimacy.enabled:
                intimacy.attach()

        except Exception as error:

            logger.warning(
                f"Intimidade desligada: {error}"
            )

        # =========================
        # PERSONALIDADE EVOLUTIVA (F3.10)
        # =========================
        # Sinais no fim de cada conversa e a reflexão diária.

        if personality_evolution.enabled:

            personality_evolution.attach()

            async_runtime.create_task(
                personality_evolution.run(),
                name="PersonalityEvolution"
            )

        # =========================
        # VISION AUTO CAPTURE
        # =========================

        if vision_auto_capture:

            async_runtime.create_task(
                vision_auto_capture.start(),
                "VisionAutoCapture"
            )

        # =========================
        # LOOP PRINCIPAL
        # =========================

        if config.get("webui", "enabled"):

            async_runtime.create_task(
                webui_server.start(),
                name="WebUI"
            )

        await self._main_loop()

    async def _tts_warmup(self):

        try:

            ready = await tts_manager.warmup()

            if not ready:

                logger.info(
                    "TTS warmup: voz em processo indisponível, "
                    "usando fallback do provider"
                )

        except asyncio.CancelledError:

            logger.info(
                "TTS warmup cancelado"
            )

            raise

        except Exception as error:

            logger.warning(
                f"Falha no warmup do TTS: {error}"
            )

    async def _llm_warmup(self):

        try:

            from cosmo.ai.llm.router import (
                get_llm_router
            )

            await get_llm_router().warmup()

        except asyncio.CancelledError:

            raise

        except Exception as error:

            logger.warning(
                f"Falha no warmup do LLM: {error}"
            )

    async def _weather_warmup(self):

        try:

            from cosmo.cognition.world.weather import (
                weather_service
            )

            await weather_service.warmup()

        except asyncio.CancelledError:

            raise

        except Exception as error:

            logger.info(
                f"Clima não buscado no boot: {error}"
            )

    async def _main_loop(self):

        if self._stop_event is None:
            self._stop_event = asyncio.Event()

        while lifecycle.is_running():

            try:

                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=1
                )

            except TimeoutError:
                pass

    def request_shutdown(
        self,
        reason: str | None = None,
        exit_code: int | None = None
    ) -> asyncio.Task:

        """
        Agenda o shutdown uma única vez (seguro para chamar
        de signal handlers). Chamadas repetidas retornam a
        mesma task.

        exit_code: código de saída do processo após o shutdown
        (só vale para a primeira solicitação).

        Não aguarde a task retornada de dentro de uma task que
        o próprio shutdown cancela (ex.: listeners do event bus).
        """

        if self._shutdown_task is None:

            if exit_code is not None:
                self.exit_code = exit_code

            logger.info(
                f"Desligamento solicitado"
                f"{f': {reason}' if reason else ''}"
            )

            self._shutdown_task = asyncio.get_running_loop().create_task(
                self.shutdown(),
                name="Shutdown"
            )

        else:

            logger.debug(
                f"Desligamento já em andamento"
                f"{f' (ignorado: {reason})' if reason else ''}"
            )

        return self._shutdown_task

    def is_shutdown_requested(
        self
    ) -> bool:

        return (
            self._shutdown_task is not None
            or self.shutdown_started
        )

    def force_exit(
        self,
        exit_code: int,
        reason: str
    ) -> None:

        """
        Saída imediata (sem esperar tasks/threads). Grava o motivo
        direto no stderr e tenta descarregar os handlers de log.
        Pode ser chamada de qualquer thread.
        """

        try:

            os.write(
                2,
                f"[Cosmo] saída forçada ({exit_code}): {reason}\n".encode()
            )

            logger.error(
                f"Saída forçada do processo "
                f"(código {exit_code}): {reason}"
            )

            for handler in logger.handlers:

                handler.flush()

        except Exception:
            pass

        finally:

            os._exit(
                exit_code
            )

    def _start_watchdog(
        self
    ) -> None:

        if self._watchdog is not None:
            return

        timeout = float(
            config.get(
                "system",
                "shutdown_watchdog_seconds",
                default=DEFAULT_SHUTDOWN_WATCHDOG_SECONDS
            )
        )

        # Thread daemon: se o shutdown (ou o fim do asyncio.run,
        # esperando threads presas do executor) travar, força a saída.
        self._watchdog = threading.Timer(
            timeout,
            lambda: self.force_exit(
                self.exit_code,
                f"desligamento não concluiu em {timeout:.0f}s"
            )
        )

        self._watchdog.daemon = True

        self._watchdog.name = "ShutdownWatchdog"

        self._watchdog.start()

    async def shutdown(self):

        if self.shutdown_started:
            return

        self.shutdown_started = True

        self._start_watchdog()

        logger.info(
            "Encerrando Zenith Cosmo 42"
        )

        lifecycle.stop()

        # Nenhuma fala espontânea enquanto desliga (a WebUI leva uns
        # segundos para encerrar antes de as tasks serem canceladas).
        behavior_engine.enabled = False

        if self._stop_event is not None:
            self._stop_event.set()

        # O rosto começa a fechar os olhos já (espera no fim).
        face_controller.request_close()

        try:

            event_bus.emit(
                SYSTEM_SHUTDOWN
            )

        except Exception as error:

            logger.warning(
                f"Falha ao emitir SYSTEM_SHUTDOWN: {error}"
            )

        # Fluxos em andamento (TTS/aplay, wakeword, comandos)
        # são cancelados primeiro: o aplay morre já aqui.
        try:

            await async_runtime.cancel_background_tasks()

        except Exception as error:

            logger.warning(
                f"Falha ao cancelar tasks de fluxo: {error}"
            )

        # WebUI primeiro: pede para o uvicorn sair sozinho
        # (fecha sockets e lifespan) antes de cancelar tasks.
        if config.get(
            "webui",
            "enabled"
        ):

            try:

                await webui_server.shutdown()

                stopped = await async_runtime.wait_task(
                    "WebUI",
                    timeout=WEBUI_STOP_TIMEOUT
                )

                if not stopped:

                    logger.warning(
                        f"WebUI não encerrou em "
                        f"{WEBUI_STOP_TIMEOUT}s; será cancelada"
                    )

            except Exception as error:

                logger.warning(
                    f"Falha ao encerrar WebUI: {error}"
                )

        try:

            await async_runtime.shutdown()

        except Exception as error:

            logger.warning(
                f"Falha ao encerrar async runtime: {error}"
            )

        try:

            await async_event_bus.shutdown()

        except Exception as error:

            logger.warning(
                f"Falha ao encerrar async event bus: {error}"
            )

        # Fecha os clientes HTTP do LLM (só se o roteador existir).
        try:

            from cosmo.ai.llm.router import (
                get_llm_router_if_ready
            )

            router = get_llm_router_if_ready()

            if router is not None:

                await asyncio.wait_for(
                    router.aclose(),
                    timeout=3
                )

        except Exception as error:

            logger.warning(
                f"Falha ao encerrar clientes do LLM: {error}"
            )

        # Cliente HTTP do STT no Groq (F4.2).
        try:

            from cosmo.audio.stt.groq_stt import (
                groq_stt
            )

            await asyncio.wait_for(
                groq_stt.aclose(),
                timeout=3
            )

        except Exception as error:

            logger.warning(
                f"Falha ao encerrar o cliente do STT: {error}"
            )

        try:

            await face_controller.close()

        except Exception as error:

            logger.warning(
                f"Falha ao encerrar o rosto: {error}"
            )

        logger.info(
            "Sistema encerrado"
        )

        shutdown_logging()


bootstrap = Bootstrap()
