import asyncio

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.events.async_event_bus import (
    async_event_bus
)

from cosmo.core.events.event_types import (
    VISION_STARTED,
    VISION_STOPPED,
    VISION_FRAME_CAPTURED,
    VISION_ERROR
)

from cosmo.vision.camera.camera_manager import (
    camera_manager
)

from cosmo.vision.vision_stream import (
    vision_stream
)


class VisionManager:

    def __init__(
        self
    ):

        self.camera_manager = camera_manager

        self.auto_capture = (
            config.get(
                "vision",
                "auto_capture"
            )
            is True
        )

        self.capture_interval = (
            config.get(
                "vision",
                "capture_interval"
            )
            or 10
        )

    async def start(
        self
    ) -> bool:

        if not self.camera_manager.enabled:

            # Desligada de propósito: não é erro nem evento vision_error.
            logger.info(
                "Visão desligada por configuração (vision.enabled=false)"
            )

            return False

        logger.info(
            "Iniciando VisionManager"
        )

        # Abrir a câmera faz retries com sleep e warmup: fora do event loop.
        started = await asyncio.to_thread(
            self.camera_manager.start
        )

        if started:

            logger.info(
                "VisionManager online"
            )

            await async_event_bus.emit(
                VISION_STARTED,
                {
                    "camera_index": self.camera_manager.camera_index
                },
                priority=async_event_bus.PRIORITY_BACKGROUND
            )

        else:

            logger.warning(
                "VisionManager não conseguiu iniciar câmera"
            )

            await async_event_bus.emit(
                VISION_ERROR,
                {
                    "error": self.camera_manager.last_error
                },
                priority=async_event_bus.PRIORITY_BACKGROUND
            )

        return started

    async def stop(
        self
    ) -> None:

        logger.info(
            "Parando VisionManager"
        )

        # stop() espera (lock) uma captura em andamento terminar antes de
        # liberar a câmera; em thread para não travar o event loop. Se a
        # task for cancelada aqui, a thread ainda conclui o release.
        await asyncio.to_thread(
            self.camera_manager.stop
        )

        await async_event_bus.emit(
            VISION_STOPPED,
            {},
            priority=async_event_bus.PRIORITY_BACKGROUND
        )

        logger.info(
            "VisionManager parado"
        )

    def capture_frame(
        self
    ):

        return self.camera_manager.capture_frame()

    async def save_snapshot(
        self
    ) -> str | None:

        # Leitura da câmera, análise de qualidade e Haar (~0,7 s) rodam numa
        # thread; o CameraManager serializa tudo com um lock, então não há
        # uso concorrente do classificador. Se a task for cancelada durante
        # o await, a thread termina o ciclo atual e libera o lock.
        snapshot_path = await asyncio.to_thread(
            self.camera_manager.save_snapshot
        )

        if snapshot_path:

            await async_event_bus.emit(
                VISION_FRAME_CAPTURED,
                {
                    "snapshot_path": snapshot_path,
                    "brightness": self.camera_manager.last_brightness,
                    "image_quality": self.camera_manager.image_quality,
                    "camera_state": self.camera_manager.camera_state,
                    "dark": (
                        snapshot_path
                        == self.camera_manager.dark_snapshot_path
                    ),
                },
                priority=async_event_bus.PRIORITY_BACKGROUND
            )

        else:

            await async_event_bus.emit(
                VISION_ERROR,
                {
                    "error": self.camera_manager.last_error,
                    "camera_state": self.camera_manager.camera_state,
                },
                priority=async_event_bus.PRIORITY_BACKGROUND
            )

        return snapshot_path

    def get_snapshot_path(
        self
    ) -> str | None:

        return self.camera_manager.snapshot_path

    def snapshot(
        self
    ) -> dict:

        camera_snapshot = self.camera_manager.snapshot()

        stream_snapshot = vision_stream.snapshot()

        return {
            **camera_snapshot,
            "auto_capture": self.auto_capture,
            "capture_interval": self.capture_interval,
            "continuous": vision_stream.enabled,
            # Presença (F2.5): absent | present | unknown (escuro).
            "presence": stream_snapshot.pop("presence"),
            "stream": stream_snapshot,
        }


vision_manager = VisionManager()
