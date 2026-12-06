"""
Rosto do Cosmo (F3.12): lado do processo principal.

Inicia o processo filho do rosto (face_process.py) e manda para ele, por
um pipe não bloqueante, o modo do runtime, a presença vista pela câmera
e o envelope de volume da fala. Nunca bloqueia o event loop: mensagem que
não cabe no pipe é descartada. Qualquer falha do rosto vira um WARNING e
o Cosmo segue sem rosto.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)


# Diretório que contém o pacote cosmo (ex.: ~/zenith).
PACKAGE_PARENT = Path(__file__).resolve().parents[3]

# Escritas até PIPE_BUF (4096) num pipe são atômicas: a mensagem chega
# inteira ou não chega.
MAX_MESSAGE_BYTES = 4000

ENVELOPE_DT = 0.04

# Atraso aproximado entre o início do aplay e o som sair.
PLAYBACK_LATENCY = 0.12


def speech_envelope(
    pcm: bytes,
    sample_rate: int,
    dt: float = ENVELOPE_DT
) -> list:

    """
    Envelope de volume (0..99) do PCM S16_LE mono, um valor a cada dt,
    normalizado pelo pico típico da própria fala.
    """

    import numpy as np

    samples = np.frombuffer(
        pcm[: len(pcm) - (len(pcm) % 2)],
        dtype="<i2"
    ).astype(np.float32)

    window = max(1, int(sample_rate * dt))
    count = len(samples) // window

    if count == 0:
        return []

    rms = np.sqrt(
        np.mean(
            samples[: count * window].reshape(count, window) ** 2,
            axis=1
        )
    )

    peak = float(np.percentile(rms, 95))

    if peak < 200.0:
        return [0] * count

    level = np.clip(rms / peak, 0.0, 1.0) ** 0.8
    # Abaixo do ruído: boca fechada.
    level[rms < 250.0] = 0.0

    return [int(v) for v in np.round(level * 99)]


class FaceController:

    def __init__(self):

        self.process = None
        self.enabled = False
        self._fd = None
        self._dead_logged = False
        self._dropped = 0
        self._mood = None

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------

    def start(self) -> bool:

        cfg = config.get("face", default={}) or {}

        if not cfg.get("enabled", False):

            logger.info(
                "Rosto desligado por configuração (face.enabled)"
            )

            return False

        try:

            self.process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "cosmo.interfaces.face.face_process",
                    json.dumps(cfg),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                cwd=str(PACKAGE_PARENT),
                # Ctrl+C no terminal não chega ao rosto: ele fecha os
                # olhos quando o Cosmo manda (ou quando o pipe fecha).
                start_new_session=True,
            )

            self._fd = self.process.stdin.fileno()
            os.set_blocking(self._fd, False)

        except Exception as error:

            logger.warning(
                f"Rosto indisponível (falha ao iniciar): {error}"
            )

            self.process = None

            return False

        self.enabled = True
        self._dead_logged = False

        from cosmo.core.runtime.runtime_state import (
            runtime_state
        )

        from cosmo.core.events.async_event_bus import (
            async_event_bus
        )

        from cosmo.core.events.event_types import (
            VISION_FRAME_CAPTURED
        )

        runtime_state.add_mode_listener(
            self.on_mode
        )

        if not getattr(self, "_subscribed", False):

            async_event_bus.subscribe(
                VISION_FRAME_CAPTURED,
                self.on_vision_frame
            )

            self._subscribed = True

        self.on_mode(
            runtime_state.mode
        )

        if self._mood:
            self.set_mood(self._mood)

        logger.info(
            f"Rosto iniciado (pid {self.process.pid})"
        )

        # Sem tela/permissão o filho sai logo: avisa sem esperar a
        # próxima mensagem.
        try:
            asyncio.get_running_loop().call_later(
                2.0,
                self.is_alive
            )

        except RuntimeError:
            pass

        return True

    def is_alive(self) -> bool:

        if self.process is None:
            return False

        code = self.process.poll()

        if code is None:
            return True

        if self.enabled and not self._dead_logged:

            self._dead_logged = True

            reason = (
                "sem tela ou sem permissão no framebuffer"
                if code == 3
                else f"código {code}"
            )

            logger.warning(
                f"Rosto encerrado ({reason}); o Cosmo segue sem rosto"
            )

        self.enabled = False

        return False

    def request_close(self) -> None:

        """Pede para o rosto fechar os olhos e sair (não bloqueia)."""

        self._send(
            {
                "quit": True
            }
        )

    async def close(
        self,
        timeout: float = 2.0
    ) -> None:

        process = self.process

        if process is None:
            return

        self.request_close()

        # Não é mais um "crash": o fim é pedido.
        self.enabled = False

        deadline = time.monotonic() + timeout

        while (
            process.poll() is None
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.05)

        try:

            if process.poll() is None:

                logger.warning(
                    "Rosto não encerrou a tempo; finalizando"
                )

                process.kill()

            process.stdin.close()

        except Exception:
            pass

        self.process = None

        logger.info(
            "Rosto encerrado"
        )

    # ------------------------------------------------------------------
    # Mensagens
    # ------------------------------------------------------------------

    def _send(
        self,
        message: dict
    ) -> bool:

        if self.process is None or not self.is_alive():
            return False

        data = (
            json.dumps(
                message,
                separators=(",", ":")
            )
            + "\n"
        ).encode()

        if len(data) > MAX_MESSAGE_BYTES:
            return False

        try:

            os.write(
                self._fd,
                data
            )

            return True

        except BlockingIOError:

            # Rosto atrasado: perde a mensagem, nunca trava o Cosmo.
            self._dropped += 1

            return False

        except OSError:

            self.is_alive()

            return False

    def on_mode(
        self,
        mode: str
    ) -> None:

        self._send(
            {
                "mode": mode
            }
        )

    async def on_vision_frame(
        self,
        data
    ) -> None:

        if self.process is None:
            return

        from cosmo.vision.vision_manager import (
            vision_manager
        )

        detection = getattr(
            vision_manager.camera_manager,
            "face_detection",
            None
        ) or {}

        if detection.get("face_detected"):

            self._send(
                {
                    "activity": "presence"
                }
            )

    def speech_started(
        self,
        pcm: bytes,
        sample_rate: int
    ) -> None:

        if self.process is None:
            return

        try:

            env = speech_envelope(
                pcm,
                sample_rate
            )

            dt = ENVELOPE_DT

            # Fala longa: reduz a resolução para caber numa mensagem.
            while len(env) > 1000:
                env = env[::2]
                dt *= 2

            self._send(
                {
                    "speech": {
                        "t0": round(time.time() + PLAYBACK_LATENCY, 3),
                        "dt": dt,
                        "env": env,
                    }
                }
            )

        except Exception as error:

            logger.debug(
                f"Rosto: envelope da fala falhou: {error}"
            )

    def set_emotion(
        self,
        emotion: str
    ) -> None:

        """Expressão da resposta (F1.6): vale a fala e alguns segundos."""

        if self.process is None:
            return

        self._send(
            {
                "emotion": str(emotion or "neutro")
            }
        )

    def set_mood(
        self,
        mood: str | None
    ) -> None:

        """
        Humor de fundo vindo dos drives (F2.2): "sonolento" (energia
        baixa), "entediado" (tédio alto) ou None. Vale só parado.
        """

        self._mood = mood

        if self.process is None:
            return

        self._send(
            {
                "mood": mood
            }
        )

    def speech_stopped(self) -> None:

        if self.process is None:
            return

        self._send(
            {
                "speech_stop": True
            }
        )


face_controller = FaceController()
