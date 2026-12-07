"""
SFace (cv2.dnn) para o reconhecimento facial (F4.1).

Recebe o frame e a linha do YuNet (caixa + 5 pontos), alinha o rosto em
112x112 e devolve o embedding normalizado (128 float32) e a nitidez do
rosto alinhado (variância do Laplaciano). ~26-45 ms por rosto no i3.
Nada sai da máquina.
"""

import threading

import cv2
import numpy as np

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.vision.detection.face_detector import (
    resolve_model_path
)


DEFAULT_SFACE_MODEL = "cosmo/models/faces/face_recognition_sface_2021dec.onnx"


class FaceEmbedder:

    def __init__(
        self,
        model_path=None
    ):

        self._lock = threading.Lock()
        self._model = None
        self._tried = False
        self.model_path = resolve_model_path(
            model_path
            or config.get("faces", "sface_model", default=DEFAULT_SFACE_MODEL)
            or DEFAULT_SFACE_MODEL
        )
        self.last_error: str | None = None

    @property
    def ready(self) -> bool:

        """
        Pode reconhecer. Não carrega o modelo (isso fica para a primeira
        chamada de embed(), na thread da câmera): só confere o arquivo.
        """

        if self._model is not None:
            return True

        if self._tried:
            return False

        return self.model_path.exists()

    def _load(self):

        if self._model is not None or self._tried:
            return self._model

        self._tried = True

        if not self.model_path.exists():

            self.last_error = f"SFace não encontrado em {self.model_path}"

            logger.warning(
                f"Reconhecimento facial desligado: {self.last_error}"
            )

            return None

        try:

            self._model = cv2.FaceRecognizerSF.create(
                str(self.model_path),
                ""
            )

            logger.info(
                f"SFace carregado ({self.model_path.name})"
            )

        except Exception as error:

            self.last_error = str(error)

            logger.warning(
                f"Reconhecimento facial desligado: SFace não carregou "
                f"({error})"
            )

        return self._model

    def embed(
        self,
        frame,
        landmarks
    ) -> tuple[np.ndarray, float] | None:

        """(embedding normalizado, nitidez) ou None."""

        model = self._load()

        if model is None or landmarks is None:
            return None

        image = frame

        if len(image.shape) == 2:

            image = cv2.cvtColor(
                image,
                cv2.COLOR_GRAY2BGR
            )

        row = np.asarray(
            landmarks,
            dtype=np.float32
        ).reshape(1, -1)

        with self._lock:

            aligned = model.alignCrop(
                image,
                row
            )

            vector = model.feature(
                aligned
            ).reshape(-1).astype(np.float32)

        norm = float(np.linalg.norm(vector))

        if norm <= 0.0:
            return None

        sharpness = float(
            cv2.Laplacian(
                cv2.cvtColor(aligned, cv2.COLOR_BGR2GRAY),
                cv2.CV_64F
            ).var()
        )

        return vector / norm, sharpness


face_embedder = FaceEmbedder()
