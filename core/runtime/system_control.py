import asyncio
from pathlib import Path

from cosmo.core.logger.logger_manager import (
    logger
)


PROJECT_ROOT = Path(__file__).resolve().parents[3]

# Saída após shutdown limpo pedindo reinício do processo.
# Sob systemd (Restart=on-failure) qualquer código != 0 faz o
# serviço subir de novo; sem COSMO_SUPERVISED=1 o main.py reexecuta.
# 75 = EX_TEMPFAIL (sysexits.h).
RESTART_EXIT_CODE = 75


class SystemControl:

    def __init__(
        self
    ):

        self.shutdown_requested = False
        self.restart_requested = False

        self.pending_action = None

    def request_shutdown(
        self
    ) -> None:

        if self.shutdown_requested:
            return

        self.shutdown_requested = True
        self.pending_action = "shutdown"

        logger.warning(
            "Shutdown solicitado por comando local"
        )

    def request_restart(
        self
    ) -> None:

        if self.restart_requested:
            return

        self.restart_requested = True
        self.pending_action = "restart"

        logger.warning(
            "Restart solicitado por comando local"
        )

    async def execute_pending_after_tts(
        self
    ) -> None:

        if not self.pending_action:
            return

        action = self.pending_action
        self.pending_action = None

        await asyncio.sleep(
            0.5
        )

        await self._cleanup_before_exit()

        if action == "shutdown":

            self._shutdown_now()

        elif action == "restart":

            self._restart_now()

    async def _cleanup_before_exit(
        self
    ) -> None:

        logger.warning(
            "Preparando encerramento seguro do Cosmo"
        )

        await self._stop_vision()

        await asyncio.sleep(
            1.0
        )

    async def _stop_vision(
        self
    ) -> None:

        try:

            from cosmo.vision.vision_auto_capture import (
                vision_auto_capture
            )

            await vision_auto_capture.stop()

            logger.info(
                "VisionAutoCapture parado antes do encerramento"
            )

        except Exception as error:

            logger.warning(
                f"Falha ao parar VisionAutoCapture: {error}"
            )

        try:

            from cosmo.vision.vision_manager import (
                vision_manager
            )

            await vision_manager.stop()

            logger.info(
                "VisionManager parado antes do encerramento"
            )

        except Exception as error:

            logger.warning(
                f"Falha ao parar VisionManager: {error}"
            )

    def _shutdown_now(
        self
    ) -> None:

        # Encerra o PROCESSO do Cosmo (não a máquina) com
        # desligamento gracioso e código 0: o systemd não reinicia.
        logger.warning(
            "Encerrando processo do Cosmo"
        )

        self._request_process_exit(
            reason="comando local: desligar",
            exit_code=0
        )

    def _restart_now(
        self
    ) -> None:

        # Reinicia o PROCESSO do Cosmo: shutdown gracioso e saída
        # com RESTART_EXIT_CODE (ver deploy/README.md).
        logger.warning(
            f"Reiniciando processo do Cosmo "
            f"(saída com código {RESTART_EXIT_CODE})"
        )

        self._request_process_exit(
            reason="comando local: reiniciar",
            exit_code=RESTART_EXIT_CODE
        )

    def _request_process_exit(
        self,
        reason: str,
        exit_code: int
    ) -> None:

        # Import tardio: o bootstrap importa os listeners, que
        # importam este módulo.
        from cosmo.core.bootstrap.bootstrap import (
            bootstrap
        )

        # Só agenda: esta coroutine roda numa task que o próprio
        # shutdown cancela, então não pode aguardar o resultado.
        bootstrap.request_shutdown(
            reason,
            exit_code=exit_code
        )


system_control = SystemControl()
