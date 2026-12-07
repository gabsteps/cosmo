import asyncio

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.vision.vision_manager import (
    vision_manager
)

from cosmo.vision.vision_stream import (
    vision_stream
)


class VisionAutoCapture:

    def __init__(
        self
    ):

        self.running = False

    async def start(
        self
    ):

        if not vision_manager.auto_capture:

            logger.info(
                "Vision auto_capture desabilitado por configuração"
            )

            return

        if self.running:

            logger.info(
                "Vision auto_capture já está rodando"
            )

            return

        self.running = True

        if vision_stream.enabled:

            logger.info(
                "Vision auto_capture iniciado (modo contínuo)"
            )

        else:

            logger.info(
                f"Vision auto_capture iniciado "
                f"(interval={vision_manager.capture_interval}s)"
            )

        try:

            started = await vision_manager.start()

        except asyncio.CancelledError:

            # A abertura roda em thread e pode concluir depois do cancel:
            # garante o release da câmera antes de propagar.
            self.running = False

            await vision_manager.stop()

            raise

        if not started:

            if not vision_manager.camera_manager.enabled:

                logger.info(
                    "Vision auto_capture não iniciado: visão desligada "
                    "por configuração"
                )

                self.running = False

                return

            if not vision_stream.enabled:

                logger.warning(
                    "Vision auto_capture não iniciou: câmera indisponível"
                )

                self.running = False

                return

            # Câmera ocupada (ex.: restart do serviço): o modo contínuo
            # tenta de novo com espera 1 -> 60 s em vez de desistir.
            logger.warning(
                "Vision auto_capture: câmera indisponível; tentando de "
                "novo em segundo plano (espera 1 -> 60 s)"
            )

        try:

            if vision_stream.enabled:

                # F2.6: captura contínua leve + presença com histerese.
                await vision_stream.run(
                    lambda: self.running,
                    start_failed=not started
                )

            while self.running:

                await vision_manager.save_snapshot()

                await asyncio.sleep(
                    vision_manager.capture_interval
                )

        except asyncio.CancelledError:

            logger.info(
                "Vision auto_capture cancelado"
            )

            raise

        except Exception as error:

            logger.exception(
                f"Erro no Vision auto_capture: {error}"
            )

        finally:

            self.running = False

            await vision_manager.stop()

            logger.info(
                "Vision auto_capture encerrado"
            )

    async def stop(
        self
    ):

        self.running = False

        vision_stream.stop()


vision_auto_capture = VisionAutoCapture()
