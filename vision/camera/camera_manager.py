from datetime import datetime, timezone
from pathlib import Path
import threading
import time

import cv2

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.vision.camera.frame_store import (
    frame_store
)

from cosmo.vision.analysis.vision_analyzer import (
    vision_analyzer
)

from cosmo.vision.detection.face_detector import (
    face_detector
)


# Frame "totalmente preto": sem nenhuma variação e média praticamente zero.
# Em produção esses frames vêm com brightness=0,00 e contrast=0,00 exatos
# (lente/obturador coberto ou sensor travado). Diagnóstico de 06/12/2026: o
# YUYV cru do driver (v4l2-ctl, sem OpenCV) já vem com todo pixel Y=16 e
# U=V=128, em 640x480 e 160x120; a conversão para cinza (0) está certa.
BLACK_FRAME_MAX_MEAN = 1.0
BLACK_FRAME_MAX_STD = 0.5

# Qualidades que não devem sobrescrever o snapshot útil (latest.jpg).
DARK_SNAPSHOT_QUALITIES = {
    "unusable_dark",
}

# Qualidades que marcam camera_state="dark" (câmera ok, cena escura).
DARK_STATE_QUALITIES = {
    "unusable_dark",
    "dark",
}

# Com a lente coberta a reabertura repete a cada cooldown: a sequência
# preta sai em um WARNING no começo e um INFO no fim; as reaberturas em
# DEBUG, com um INFO de resumo neste intervalo (s).
BLACK_SUMMARY_INTERVAL = 600.0

# Pouca luz (2026-12-07): esta webcam com autoexposição entrega zeros no
# escuro; a reabertura traz a imagem de volta escura por 3-6 s e ela cai
# de novo. Voltar com estas qualidades não encerra a sequência: se ficar
# preto de novo em black_frame_relapse_seconds, é a mesma sequência (o
# backoff continua crescendo até o teto).
FRAGILE_RECOVERY_QUALITIES = {
    "unusable_dark",
    "dark",
    "low_light",
}

BLACK_FRAME_RELAPSE_SECONDS = 30.0

CAMERA_STATE_UNKNOWN = "unknown"
CAMERA_STATE_OK = "ok"
CAMERA_STATE_BLACK = "black"
CAMERA_STATE_DARK = "dark"
CAMERA_STATE_ERROR = "error"

# Situação da imagem servida na WebUI (latest.jpg), para não mostrar um
# quadro velho como se fosse atual:
#   live  - imagem recente e câmera ok
#   black - a câmera está entregando quadros pretos; a imagem é a última boa
#   dark  - cena escura (quadros escuros não sobrescrevem latest.jpg)
#   error - câmera com erro/fechada; a imagem é antiga
#   stale - imagem mais velha que vision.snapshot_stale_seconds
#   none  - não há imagem
SNAPSHOT_STALE_SECONDS = 30.0

# Valores V4L2 de auto_exposure (o backend V4L2 do OpenCV repassa como estão
# em CAP_PROP_AUTO_EXPOSURE): 1 = manual, 3 = automático (aperture priority).
V4L2_AUTO_EXPOSURE_MANUAL = 1
V4L2_AUTO_EXPOSURE_AUTO = 3


class CameraManager:

    def __init__(
        self
    ):

        self.enabled = (
            config.get(
                "vision",
                "enabled"
            )
            is not False
        )

        self.camera_index = config.get(
            "vision",
            "camera_index"
        )

        self.width = config.get(
            "vision",
            "width"
        )

        self.height = config.get(
            "vision",
            "height"
        )

        self.grayscale = config.get(
            "vision",
            "grayscale"
        )

        # F4.1: o SFace usa o frame colorido (mesmo com grayscale); a
        # detecção e o resto da visão seguem com o cinza.
        self.keep_color = (
            config.get("faces", "recognition_enabled", default=True)
            is not False
            and config.get("faces", "color", default=True) is not False
        )

        self.last_color_frame = None

        self.snapshot_path = config.get(
            "vision",
            "snapshot_path"
        )

        self.warmup_frames = config.get(
            "vision",
            "warmup_frames"
        )

        self.camera_open_retries = (
            config.get(
                "vision",
                "camera_open_retries"
            )
            or 5
        )

        self.camera_open_retry_delay = (
            config.get(
                "vision",
                "camera_open_retry_delay"
            )
            or 1.0
        )

        self.frame_flush_reads = (
            config.get(
                "vision",
                "frame_flush_reads"
            )
            or 6
        )

        self.frame_flush_delay = (
            config.get(
                "vision",
                "frame_flush_delay"
            )
            or 0.03
        )

        self.camera_buffer_size = (
            config.get(
                "vision",
                "camera_buffer_size"
            )
            or 1
        )

        self.black_frame_limit = config.get(
            "vision",
            "black_frame_limit",
            default=3
        )

        self.black_frame_reopen_cooldown = config.get(
            "vision",
            "black_frame_reopen_cooldown",
            default=60.0
        )

        # Backoff exponencial da reabertura por frames pretos (quarto no
        # breu pode dar média 0/desvio 0 a noite toda): 60 -> 120 -> 240 ...
        # até este teto; volta ao valor base quando a imagem normaliza.
        self.black_frame_reopen_max_cooldown = config.get(
            "vision",
            "black_frame_reopen_max_cooldown",
            default=900.0
        )
        
        
        # A webcam (UVC 13d3:5a11) às vezes trava a exposição automática e
        # passa a mandar quadros constantes Y=16 (preto) já do próprio
        # dispositivo; reabrir não resolve, mas alternar auto_exposure
        # manual -> automático com a câmera transmitindo destrava. Feito a
        # cada reabertura por frames pretos (mesmo backoff).
        self.black_frame_ae_kick = (
            config.get(
                "vision",
                "black_frame_ae_kick",
                default=True
            )
            is not False
        )

        self.ae_kick_count = 0

        # Acima desta idade (s) a imagem servida na WebUI é marcada "stale".
        self.snapshot_stale_seconds = config.get(
            "vision",
            "snapshot_stale_seconds",
            default=SNAPSHOT_STALE_SECONDS
        )

        if (
            not isinstance(
                self.snapshot_stale_seconds,
                int | float
            )
            or isinstance(
                self.snapshot_stale_seconds,
                bool
            )
            or self.snapshot_stale_seconds <= 0
        ):

            self.snapshot_stale_seconds = SNAPSHOT_STALE_SECONDS

        # Câmera contínua (F2.6): grabs descartados antes de cada leitura
        # para não pegar o frame parado no buffer do driver (grab não
        # converte a imagem; custa só a espera do próximo frame).
        self.stream_flush_grabs = config.get(
            "vision",
            "stream_flush_grabs",
            default=1
        )

        if (
            not isinstance(
                self.stream_flush_grabs,
                int
            )
            or isinstance(
                self.stream_flush_grabs,
                bool
            )
            or self.stream_flush_grabs < 0
        ):

            self.stream_flush_grabs = 1

        required_settings = {
            "vision.camera_index": self.camera_index,
            "vision.width": self.width,
            "vision.height": self.height,
            "vision.grayscale": self.grayscale,
            "vision.snapshot_path": self.snapshot_path,
            "vision.warmup_frames": self.warmup_frames,
        }

        missing_settings = [
            key
            for key, value in required_settings.items()
            if value is None
        ]

        if missing_settings:

            raise RuntimeError(
                "Configurações obrigatórias ausentes para Vision: "
                + ", ".join(
                    missing_settings
                )
            )

        if not isinstance(
            self.warmup_frames,
            int
        ) or self.warmup_frames < 0:

            raise RuntimeError(
                "Configuração inválida: vision.warmup_frames deve ser inteiro >= 0"
            )

        if not isinstance(
            self.width,
            int
        ) or self.width <= 0:

            raise RuntimeError(
                "Configuração inválida: vision.width deve ser inteiro > 0"
            )

        if not isinstance(
            self.height,
            int
        ) or self.height <= 0:

            raise RuntimeError(
                "Configuração inválida: vision.height deve ser inteiro > 0"
            )

        if (
            not isinstance(
                self.camera_open_retries,
                int
            )
            or self.camera_open_retries <= 0
        ):

            raise RuntimeError(
                "Configuração inválida: vision.camera_open_retries deve ser inteiro > 0"
            )

        if (
            not isinstance(
                self.camera_open_retry_delay,
                int | float
            )
            or self.camera_open_retry_delay < 0
        ):

            raise RuntimeError(
                "Configuração inválida: vision.camera_open_retry_delay deve ser número >= 0"
            )

        if (
            not isinstance(
                self.frame_flush_reads,
                int
            )
            or self.frame_flush_reads <= 0
        ):

            raise RuntimeError(
                "Configuração inválida: vision.frame_flush_reads deve ser inteiro > 0"
            )

        if (
            not isinstance(
                self.frame_flush_delay,
                int | float
            )
            or self.frame_flush_delay < 0
        ):

            raise RuntimeError(
                "Configuração inválida: vision.frame_flush_delay deve ser número >= 0"
            )

        if (
            not isinstance(
                self.camera_buffer_size,
                int
            )
            or self.camera_buffer_size <= 0
        ):

            raise RuntimeError(
                "Configuração inválida: vision.camera_buffer_size deve ser inteiro > 0"
            )

        if (
            not isinstance(
                self.black_frame_limit,
                int
            )
            or isinstance(
                self.black_frame_limit,
                bool
            )
            or self.black_frame_limit <= 0
        ):

            raise RuntimeError(
                "Configuração inválida: vision.black_frame_limit deve ser inteiro > 0"
            )

        if (
            not isinstance(
                self.black_frame_reopen_cooldown,
                int | float
            )
            or self.black_frame_reopen_cooldown < 0
        ):

            raise RuntimeError(
                "Configuração inválida: vision.black_frame_reopen_cooldown deve ser número >= 0"
            )

        if (
            not isinstance(
                self.black_frame_reopen_max_cooldown,
                int | float
            )
            or self.black_frame_reopen_max_cooldown
            < self.black_frame_reopen_cooldown
        ):

            raise RuntimeError(
                "Configuração inválida: vision.black_frame_reopen_max_cooldown "
                "deve ser número >= vision.black_frame_reopen_cooldown"
            )

        snapshot_file = Path(
            self.snapshot_path
        )

        self.dark_snapshot_path = str(
            snapshot_file.with_name(
                f"{snapshot_file.stem}_dark{snapshot_file.suffix or '.jpg'}"
            )
        )

        # Serializa câmera, analisador e classificador: a captura roda em
        # thread (asyncio.to_thread) e stop() pode vir do event loop.
        self._lock = threading.RLock()

        # Relógio monotônico injetável (testes do backoff de reabertura).
        self._monotonic = time.monotonic

        self.camera_state = CAMERA_STATE_UNKNOWN
        self.consecutive_black_frames = 0
        self.camera_reopen_count = 0
        self.last_camera_reopen_at = None
        self._last_reopen_monotonic = None
        self._reopen_delay = float(
            self.black_frame_reopen_cooldown
        )

        # Disponibilidade lida pelo event loop (status/API) sem tocar no
        # objeto cv2: atualizada só sob self._lock (start/release/leitura).
        self._available = False

        # stop() pedido: a reabertura automática (frames pretos e leitura
        # contínua) não pode reabrir a câmera depois do shutdown.
        self._stop_requested = False

        # Estado da sequência preta atual (zerado quando a imagem volta).
        self.black_summary_interval = BLACK_SUMMARY_INTERVAL
        self._black_warned = False
        self._black_sequence_reopens = 0
        self._black_sequence_started = None
        self._last_black_summary = None
        # Imagem voltou escura após pretos: espera para ver se recai.
        self._black_recovered_at = None
        self._black_relapses = 0
        self.black_frame_relapse_seconds = float(
            config.get(
                "vision",
                "black_frame_relapse_seconds",
                default=BLACK_FRAME_RELAPSE_SECONDS
            )
        )

        self.capture = None
        self.active = False
        self.last_error = None
        self.started_at = None
        self.last_brightness = None
        self.image_quality = "unknown"
        self.image_metrics = {}

        self.face_detection = {
            "enabled": False,
            "detection_ready": False,
            "skipped": True,
            "skip_reason": "not_initialized",
            "face_detected": False,
            "face_count": 0,
            "faces": [],
            "largest_face": None,
            "last_error": None,
        }
        
        logger.info(
            f"Vision config carregada: "
            f"camera_index={self.camera_index}, "
            f"width={self.width}, "
            f"height={self.height}, "
            f"grayscale={self.grayscale}, "
            f"snapshot_path={self.snapshot_path}, "
            f"warmup_frames={self.warmup_frames}, "
            f"camera_open_retries={self.camera_open_retries}, "
            f"camera_open_retry_delay={self.camera_open_retry_delay}, "
            f"frame_flush_reads={self.frame_flush_reads}, "
            f"frame_flush_delay={self.frame_flush_delay}, "
            f"camera_buffer_size={self.camera_buffer_size}, "
            f"blur_threshold={vision_analyzer.blur_threshold}, "
            f"black_frame_limit={self.black_frame_limit}, "
            f"black_frame_reopen_cooldown={self.black_frame_reopen_cooldown}, "
            f"black_frame_reopen_max_cooldown={self.black_frame_reopen_max_cooldown}, "
            f"black_frame_ae_kick={self.black_frame_ae_kick}"
        )

    def start(
        self
    ) -> bool:

        with self._lock:

            self._stop_requested = False

            return self._start_locked()

    def _start_locked(
        self,
        quiet: bool = False,
        attempts: int | None = None
    ) -> bool:

        # quiet=True (reabertura por frames pretos): logs de rotina em DEBUG.
        log_info = logger.debug if quiet else logger.info
        log_warning = logger.debug if quiet else logger.warning

        if not self.enabled:

            logger.info(
                "Vision desabilitada por configuração"
            )

            return False

        if (
            self.active
            and self.capture
            and self.capture.isOpened()
        ):

            log_info(
                "CameraManager já está ativo"
            )

            return True

        try:

            log_info(
                f"Iniciando câmera index={self.camera_index}"
            )

            self.capture = None

            attempts = attempts or self.camera_open_retries

            for attempt in range(
                1,
                attempts + 1
            ):

                log_info(
                    f"Tentando abrir câmera index={self.camera_index} "
                    f"(tentativa {attempt}/{attempts})"
                )

                capture = cv2.VideoCapture(
                    self.camera_index
                )

                if capture.isOpened():

                    self.capture = capture

                    break

                capture.release()

                if attempt < attempts:

                    time.sleep(
                        self.camera_open_retry_delay
                    )

            if not self.capture or not self.capture.isOpened():

                self.last_error = (
                    f"Não foi possível abrir câmera index={self.camera_index} "
                    f"após {attempts} tentativas"
                )

                log_warning(
                    self.last_error
                )

                self.capture = None
                self.active = False
                self._available = False
                self.camera_state = CAMERA_STATE_ERROR

                return False

            self.capture.set(
                cv2.CAP_PROP_BUFFERSIZE,
                self.camera_buffer_size
            )

            self.capture.set(
                cv2.CAP_PROP_FRAME_WIDTH,
                self.width
            )

            self.capture.set(
                cv2.CAP_PROP_FRAME_HEIGHT,
                self.height
            )

            self._warmup_camera()

            self.active = True
            self._available = True
            self.last_error = None
            self.started_at = datetime.now(
                timezone.utc
            ).isoformat()

            log_info(
                "CameraManager online"
            )

            return True

        except Exception as error:

            self.last_error = str(
                error
            )

            self.active = False
            self._available = False
            self.camera_state = CAMERA_STATE_ERROR

            if self.capture:

                try:

                    self.capture.release()

                except Exception as release_error:

                    logger.warning(
                        f"Falha ao liberar câmera após erro: {release_error}"
                    )

            self.capture = None

            logger.exception(
                f"Erro ao iniciar câmera: {error}"
            )

            return False

    def stop(
        self
    ) -> None:

        with self._lock:

            self._stop_requested = True

            self._release_capture()

            logger.info(
                "CameraManager parado"
            )

    def _release_capture(
        self
    ) -> None:

        if self.capture:

            try:

                self.capture.release()

            except Exception as error:

                logger.warning(
                    f"Falha ao liberar câmera: {error}"
                )

        self.capture = None
        self.active = False
        self._available = False

    def capture_frame(
        self
    ):

        with self._lock:

            return self._capture_frame_locked()

    def _capture_frame_locked(
        self
    ):

        if not self.enabled:

            self.last_error = (
                "Vision desabilitada por configuração"
            )

            return None

        if not self.active or not self.capture:

            started = self._start_locked()

            if not started:

                return None

        try:

            ok, frame = self._read_fresh_frame()

            logger.debug(
                f"Frame fresco lido após flush_reads={self.frame_flush_reads}"
            )

            if not ok or frame is None:

                self.last_error = (
                    "Falha ao capturar frame da câmera"
                )

                self.camera_state = CAMERA_STATE_ERROR
                self._available = False

                logger.warning(
                    self.last_error
                )

                return None

            self._available = True

            if self.grayscale:

                frame = cv2.cvtColor(
                    frame,
                    cv2.COLOR_BGR2GRAY
                )

            analysis = vision_analyzer.analyze(
                frame
            )

            self.image_metrics = analysis

            self.last_brightness = analysis.get(
                "brightness_mean"
            )

            self.image_quality = analysis.get(
                "image_quality",
                "unknown"
            )

            self.face_detection = face_detector.detect(
                frame,
                image_metrics=analysis
            )
            
            logger.info(
                f"Frame capturado: "
                f"brightness={analysis.get('brightness_mean', 0.0):.2f}, "
                f"contrast={analysis.get('brightness_std', 0.0):.2f}, "
                f"dark_ratio={analysis.get('dark_ratio', 0.0):.2f}, "
                f"bright_ratio={analysis.get('bright_ratio', 0.0):.2f}, "
                f"overexposed_ratio={analysis.get('overexposed_ratio', 0.0):.2f}, "
                f"blur_score={analysis.get('blur_score', 0.0):.2f}, "
                f"backlit_score={analysis.get('backlit_score', 0.0):.2f}, "
                f"quality={self.image_quality}, "
                f"face_ready={analysis.get('face_ready', False)}, "
                f"face_count={self.face_detection.get('face_count', 0)}"
            )

            frame_store.set_frame(
                frame
            )

            self.last_error = None

            self._update_camera_state(
                analysis
            )

            return frame

        except Exception as error:

            self.last_error = str(
                error
            )

            self.camera_state = CAMERA_STATE_ERROR

            logger.exception(
                f"Erro ao capturar frame: {error}"
            )

            return None

    def save_snapshot(
        self
    ) -> str | None:

        """
        Captura, analisa, detecta e grava o snapshot. Bloqueante: chame via
        asyncio.to_thread a partir do event loop.

        Frames pretos/unusable_dark vão para latest_dark.jpg (caminho
        retornado) e não sobrescrevem latest.jpg (o último frame útil,
        servido na WebUI).
        """

        with self._lock:

            frame = self._capture_frame_locked()

            if frame is None:

                return None

            if self.is_dark_frame():

                dark_path = frame_store.save_snapshot(
                    self.dark_snapshot_path,
                    dark=True
                )

                logger.debug(
                    f"Frame escuro (quality={self.image_quality}, "
                    f"camera_state={self.camera_state}) salvo em "
                    f"{self.dark_snapshot_path}; latest.jpg preservado"
                )

                return dark_path

            return frame_store.save_snapshot(
                self.snapshot_path
            )

    # =========================
    # CÂMERA CONTÍNUA (F2.6)
    # =========================
    # Passos separados e baratos, cada um sob o lock e chamados de uma
    # thread (asyncio.to_thread) pelo VisionStream: ler o frame, analisar
    # (qualidade + vigia de pretos), detectar rostos e gravar o snapshot.

    def reopen_for_stream(
        self
    ) -> bool:

        """
        Reabre a câmera em silêncio, nunca depois de um stop(). Uma
        tentativa só (sem sleep com o lock preso): quem repete é o
        backoff do VisionStream.
        """

        with self._lock:

            if self._stop_requested or not self.enabled:

                return False

            return self._start_locked(
                quiet=True,
                attempts=1
            )

    def read_stream_frame(
        self
    ):

        """
        Um frame (cinza se vision.grayscale), sem análise nem detecção.
        Não abre a câmera: devolve None se ela estiver fechada.
        """

        with self._lock:

            if (
                not self.enabled
                or not self.active
                or self.capture is None
            ):

                return None

            error_message = "Falha ao capturar frame da câmera"

            try:

                for _ in range(
                    self.stream_flush_grabs
                ):

                    self.capture.grab()

                ok, frame = self.capture.read()

            except Exception as error:

                ok, frame = False, None
                error_message = f"Falha ao ler frame da câmera: {error}"

            if not ok or frame is None:

                self.last_error = error_message

                self.camera_state = CAMERA_STATE_ERROR
                self._available = False

                return None

            self._available = True

            self.last_color_frame = (
                frame
                if self.keep_color and len(frame.shape) == 3
                else None
            )

            if self.grayscale and len(frame.shape) == 3:

                frame = cv2.cvtColor(
                    frame,
                    cv2.COLOR_BGR2GRAY
                )

            return frame

    def release_for_stream(
        self
    ) -> None:

        """Fecha a câmera após falhas de leitura (o stream reabre depois)."""

        with self._lock:

            self._release_capture()

    def analyze_stream_frame(
        self,
        frame
    ) -> dict:

        """
        Qualidade da imagem + vigia de frames pretos (com o backoff de
        reabertura de sempre). Guarda o frame no frame_store.
        """

        with self._lock:

            analysis = vision_analyzer.analyze(
                frame
            )

            self.image_metrics = analysis

            self.last_brightness = analysis.get(
                "brightness_mean"
            )

            self.image_quality = analysis.get(
                "image_quality",
                "unknown"
            )

            frame_store.set_frame(
                frame
            )

            self.last_error = None

            self._update_camera_state(
                analysis
            )

            return analysis

    def detect_stream_faces(
        self,
        frame,
        analysis: dict,
        detect_scale: float = 0.5,
        scale_factor: float | None = None,
        allow_blurred: bool = True,
        min_size: int | None = None,
        min_area_ratio: float | None = None
    ) -> dict:

        with self._lock:

            self.face_detection = face_detector.detect(
                frame,
                image_metrics=analysis,
                detect_scale=detect_scale,
                scale_factor=scale_factor,
                verbose=False,
                allow_blurred=allow_blurred,
                min_size=min_size,
                min_area_ratio=min_area_ratio
            )

            return self.face_detection

    def save_stream_snapshot(
        self
    ) -> str | None:

        """Grava o último frame analisado (escuro vai para latest_dark)."""

        with self._lock:

            if self.is_dark_frame():

                return frame_store.save_snapshot(
                    self.dark_snapshot_path,
                    dark=True
                )

            return frame_store.save_snapshot(
                self.snapshot_path
            )

    def is_dark_state(
        self
    ) -> bool:

        """Cena escura/preta: a presença fica "unknown"."""

        return (
            self.consecutive_black_frames > 0
            or self.image_quality in DARK_STATE_QUALITIES
            # Voltou escura de uma sequência preta: ainda é escuro.
            or self._black_recovered_at is not None
        )

    def is_dark_frame(
        self
    ) -> bool:

        return (
            self.image_quality in DARK_SNAPSHOT_QUALITIES
            or self.consecutive_black_frames > 0
        )

    @staticmethod
    def is_black_frame(
        analysis: dict
    ) -> bool:

        mean = analysis.get(
            "brightness_mean"
        )

        std = analysis.get(
            "brightness_std"
        )

        if mean is None or std is None:

            return False

        return (
            float(mean) <= BLACK_FRAME_MAX_MEAN
            and float(std) <= BLACK_FRAME_MAX_STD
        )

    def _update_camera_state(
        self,
        analysis: dict
    ) -> None:

        now = self._monotonic()

        if self.is_black_frame(
            analysis
        ):

            self.consecutive_black_frames += 1

            if self.consecutive_black_frames < self.black_frame_limit:

                return

            if self._black_recovered_at is not None:

                # Recaída: voltou escura e caiu de novo. Mesma sequência
                # (sem novo WARNING; o backoff segue crescendo).
                self._black_recovered_at = None
                self._black_relapses += 1

                logger.debug(
                    f"Vision: câmera preta de novo (recaída "
                    f"#{self._black_relapses} da sequência)"
                )

            if not self._black_warned:

                self._black_warned = True
                self._black_sequence_started = now
                self._last_black_summary = self._black_sequence_started

                logger.warning(
                    f"Vision: {self.consecutive_black_frames} frames "
                    f"totalmente pretos seguidos (brightness≈0, contrast≈0): "
                    f"lente/obturador coberto, escuro demais ou falha do "
                    f"sensor; reabrindo com espera crescente até "
                    f"{float(self.black_frame_reopen_max_cooldown):.0f}s "
                    f"(detalhes em DEBUG)"
                )

            self.camera_state = CAMERA_STATE_BLACK

            self._maybe_log_black_summary(
                now
            )

            self._maybe_reopen_camera()

            return

        in_sequence = self._black_warned

        if in_sequence and self.image_quality in FRAGILE_RECOVERY_QUALITIES:

            if self._black_recovered_at is None:

                self._black_recovered_at = now

            if now - self._black_recovered_at < self.black_frame_relapse_seconds:

                # Voltou escura: espera para saber se é de verdade.
                self.consecutive_black_frames = 0
                self.camera_state = CAMERA_STATE_DARK

                return

        if in_sequence:

            elapsed = now - (
                self._black_sequence_started
                if self._black_sequence_started is not None
                else now
            )

            logger.info(
                f"Vision: câmera voltou a entregar imagem após "
                f"{elapsed / 60:.0f} min de frames pretos, "
                f"{self._black_sequence_reopens} reaberturas e "
                f"{self._black_relapses} recaídas "
                f"(quality={self.image_quality})"
            )

        self.consecutive_black_frames = 0
        self._black_warned = False
        self._black_sequence_reopens = 0
        self._black_sequence_started = None
        self._last_black_summary = None
        self._black_recovered_at = None
        self._black_relapses = 0
        self._reopen_delay = float(
            self.black_frame_reopen_cooldown
        )

        if self.image_quality in DARK_STATE_QUALITIES:

            self.camera_state = CAMERA_STATE_DARK

        else:

            self.camera_state = CAMERA_STATE_OK

    def _maybe_reopen_camera(
        self
    ) -> bool:

        if self._stop_requested:

            return False

        now = self._monotonic()

        if (
            self._last_reopen_monotonic is not None
            and now - self._last_reopen_monotonic
            < self._reopen_delay
        ):

            remaining = self._reopen_delay - (
                now - self._last_reopen_monotonic
            )

            logger.debug(
                f"Vision: reabertura da câmera adiada pelo backoff "
                f"(faltam {remaining:.0f}s)"
            )

            return False

        if self._black_sequence_reopens > 0:

            # A partir da 2ª reabertura da sequência, dobra a espera.
            self._reopen_delay = min(
                self._reopen_delay * 2,
                float(
                    self.black_frame_reopen_max_cooldown
                )
            )

        self._last_reopen_monotonic = now
        self.camera_reopen_count += 1
        self._black_sequence_reopens += 1
        self.last_camera_reopen_at = datetime.now(
            timezone.utc
        ).isoformat()

        # Reaberturas em DEBUG: a sequência já avisou no começo (WARNING)
        # e avisa no fim (INFO), com resumo a cada 10 min.
        log_reopen = logger.debug

        log_reopen(
            f"Vision: reabrindo câmera index={self.camera_index} por frames "
            f"pretos (reabertura #{self._black_sequence_reopens} desta "
            f"sequência, próxima no mínimo em "
            f"{self._reopen_delay:.0f}s)"
        )

        self._release_capture()

        reopened = self._start_locked(
            quiet=True
        )

        if not reopened:

            log_reopen(
                f"Vision: falha ao reabrir câmera após frames pretos: "
                f"{self.last_error}"
            )

            # _start_locked já marcou camera_state=error; o próximo ciclo
            # tenta abrir de novo pelo caminho normal de capture_frame.
            return False

        if self.black_frame_ae_kick:

            kicked = self._kick_auto_exposure()

            log_reopen(
                f"Vision: auto_exposure alternado manual -> automático "
                f"após reabrir: {'ok' if kicked else 'não aplicado'}"
            )

        # Câmera reaberta; o estado continua "black" até chegar um frame
        # normal (o contador de pretos não é zerado aqui).
        self.camera_state = CAMERA_STATE_BLACK

        return True

    def _kick_auto_exposure(
        self
    ) -> bool:

        """
        Alterna auto_exposure manual -> automático com a câmera aberta e
        transmitindo (chamar sob self._lock, depois do warmup). Só mexe se a
        exposição já estava em automático (não sobrescreve ajuste manual) e
        sempre devolve o valor automático. Custa ~0,15 s.
        """

        if not self.capture:

            return False

        try:

            current = self.capture.get(
                cv2.CAP_PROP_AUTO_EXPOSURE
            )

        except Exception as error:

            logger.debug(
                f"Vision: auto_exposure ilegível: {error}"
            )

            return False

        if current != V4L2_AUTO_EXPOSURE_AUTO:

            return False

        try:

            self.capture.set(
                cv2.CAP_PROP_AUTO_EXPOSURE,
                V4L2_AUTO_EXPOSURE_MANUAL
            )

            # Um quadro no modo manual para a câmera aplicar a troca.
            self.capture.read()

        except Exception as error:

            logger.debug(
                f"Vision: falha ao alternar auto_exposure: {error}"
            )

        finally:

            try:

                restored = self.capture.set(
                    cv2.CAP_PROP_AUTO_EXPOSURE,
                    V4L2_AUTO_EXPOSURE_AUTO
                )

            except Exception as error:

                logger.warning(
                    f"Vision: falha ao devolver auto_exposure ao "
                    f"automático: {error}"
                )

                return False

        if restored:

            self.ae_kick_count += 1

        return bool(
            restored
        )

    def _maybe_log_black_summary(
        self,
        now: float
    ) -> None:

        if (
            self._last_black_summary is None
            or now - self._last_black_summary < self.black_summary_interval
        ):

            return

        self._last_black_summary = now

        elapsed = now - (
            self._black_sequence_started
            if self._black_sequence_started is not None
            else now
        )

        logger.info(
            f"Vision: câmera ainda preta há {elapsed / 60:.0f} min, "
            f"{self._black_sequence_reopens} reaberturas, "
            f"{self._black_relapses} recaídas, próxima reabertura em até "
            f"{self._reopen_delay:.0f}s (lente coberta ou escuro demais?)"
        )

    def is_available(
        self
    ) -> bool:

        # Só atributos Python: pode ser chamado do event loop enquanto a
        # thread de captura reabre/libera a câmera.
        return (
            self.enabled
            and self._available
        )

    def snapshot(
        self
    ) -> dict:

        frame_snapshot = frame_store.snapshot()

        served = self.served_snapshot_info(
            frame_snapshot.get(
                "last_snapshot_path"
            )
        )

        return {
            "enabled": self.enabled,
            "camera_active": self.active,
            "camera_available": self.is_available(),
            "camera_index": self.camera_index,
            "width": self.width,
            "height": self.height,
            "grayscale": self.grayscale,
            "started_at": self.started_at,
            "last_error": self.last_error,
            "camera_state": self.camera_state,
            "consecutive_black_frames": self.consecutive_black_frames,
            "black_frame_limit": self.black_frame_limit,
            "camera_reopen_count": self.camera_reopen_count,
            "ae_kick_count": self.ae_kick_count,
            "camera_reopen_backoff": self._reopen_delay,
            "last_camera_reopen_at": self.last_camera_reopen_at,
            "blur_threshold": vision_analyzer.blur_threshold,
            "last_brightness": self.last_brightness,
            "image_quality": self.image_quality,
            "image_metrics": self.image_metrics,
            "face_detection": self.face_detection,
            "last_frame_at": frame_snapshot.get(
                "last_frame_at"
            ),
            "last_snapshot_path": frame_snapshot.get(
                "last_snapshot_path"
            ),
            "last_snapshot_at": frame_snapshot.get(
                "last_snapshot_at"
            ),
            "last_dark_snapshot_path": frame_snapshot.get(
                "last_dark_snapshot_path"
            ),
            "last_dark_snapshot_at": frame_snapshot.get(
                "last_dark_snapshot_at"
            ),
            "has_frame": frame_snapshot.get(
                "has_frame"
            ),
            # Imagem que a WebUI serve (latest.jpg): quando foi gravada e
            # se é atual (live) ou velha (black/dark/error/stale/none).
            "snapshot_file_at": served["file_at"],
            "snapshot_age_seconds": served["age_seconds"],
            "snapshot_status": served["status"],
        }

    def get_served_snapshot_path(
        self,
        last_snapshot_path: str | None = None
    ) -> str:

        return last_snapshot_path or self.snapshot_path

    def served_snapshot_info(
        self,
        last_snapshot_path: str | None = None
    ) -> dict:

        """
        Idade e situação do arquivo servido em /api/vision/snapshot. Só lê
        atributos e o mtime do arquivo: pode rodar no event loop.
        """

        path = Path(
            self.get_served_snapshot_path(
                last_snapshot_path
            )
        )

        try:

            mtime = path.stat().st_mtime

        except OSError:

            return {
                "file_at": None,
                "age_seconds": None,
                "status": "none",
            }

        age = max(
            0.0,
            time.time() - mtime
        )

        file_at = datetime.fromtimestamp(
            mtime,
            timezone.utc
        ).isoformat()

        state = self.camera_state

        if state == CAMERA_STATE_BLACK:

            status = "black"

        elif (
            state == CAMERA_STATE_ERROR
            or not self.is_available()
        ):

            status = "error"

        elif age > self.snapshot_stale_seconds:

            status = (
                "dark"
                if state == CAMERA_STATE_DARK
                else "stale"
            )

        else:

            status = "live"

        return {
            "file_at": file_at,
            "age_seconds": round(
                age,
                1
            ),
            "status": status,
        }

    def _warmup_camera(
        self
    ) -> None:

        if not self.capture:

            return

        failed_reads = 0

        for _ in range(
            self.warmup_frames
        ):

            ok, _ = self.capture.read()

            if not ok:

                failed_reads += 1

        if failed_reads:

            logger.warning(
                f"Warmup da câmera teve {failed_reads} falhas de leitura"
            )

    def _read_fresh_frame(
        self
    ):

        if not self.capture:

            return False, None

        last_ok = False
        last_frame = None

        for _ in range(
            self.frame_flush_reads
        ):

            ok, frame = self.capture.read()

            if ok and frame is not None:

                last_ok = True
                last_frame = frame

            if self.frame_flush_delay > 0:

                time.sleep(
                    self.frame_flush_delay
                )

        return last_ok, last_frame


camera_manager = CameraManager()