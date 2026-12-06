"""
Rosto do Cosmo (F3.12): processo filho que desenha na tela.

    python -m cosmo.interfaces.face.face_process '<config json>'

Lê mensagens JSON (uma por linha) no stdin:
    {"mode": "listening"}             modo do runtime
    {"activity": "presence"}          interação (ex.: rosto na câmera)
    {"speech": {"t0", "dt", "env"}}   envelope da fala (0..99)
    {"speech_stop": true}
    {"emotion": "feliz"}              expressão da resposta (F1.6)
    {"mood": "entediado"}             humor de fundo dos drives (F2.2)
    {"quit": true}                    fecha os olhos e sai

EOF no stdin (o Cosmo morreu) ou SIGTERM também fecham os olhos e saem.
Não importa nada do Cosmo além do próprio rosto (sem logger/config):
os avisos vão para o stderr (journal). Código de saída 3 = sem tela.
"""

import json
import os
import select
import signal
import sys
import time
from pathlib import Path

from cosmo.interfaces.face.face_model import (
    ASLEEP,
    FaceModel
)

from cosmo.interfaces.face.face_render import (
    BufferOutput,
    FaceRenderer,
    FramebufferOutput
)


EXIT_NO_DISPLAY = 3

# Redesenha a tela inteira de tempos em tempos (apaga o que o console
# de texto eventualmente escreveu por cima).
FULL_REFRESH_SECONDS = 5.0


def _warn(message: str) -> None:

    print(f"[face] {message}", file=sys.stderr, flush=True)


class Backlight:

    """Brilho do painel, só se o /sys permitir escrita."""

    def __init__(
        self,
        percent: float
    ):

        self.path = None
        self.original = None
        self.percent = percent

        for device in sorted(Path("/sys/class/backlight").glob("*")):

            brightness = device / "brightness"

            if os.access(brightness, os.W_OK):

                self.path = brightness
                self.max = int((device / "max_brightness").read_text())
                self.original = int(brightness.read_text())
                break

        self.dimmed = False

    def set_dim(
        self,
        dim: bool
    ) -> None:

        if self.path is None or dim == self.dimmed:
            return

        try:

            value = (
                max(1, int(self.max * self.percent / 100))
                if dim
                else self.original
            )

            self.path.write_text(str(value))
            self.dimmed = dim

        except OSError as error:

            _warn(f"backlight indisponível: {error}")
            self.path = None


def _parse_color(value):

    if (
        isinstance(value, (list, tuple))
        and len(value) == 3
    ):
        return tuple(int(c) for c in value)

    return None


def _handle(
    model: FaceModel,
    message: dict,
    now: float
) -> None:

    if "mode" in message:
        model.set_mode(str(message["mode"]), now)

    if "activity" in message:
        model.activity(now)

    if "speech" in message:
        speech = message["speech"]
        model.speech(
            speech.get("t0", now),
            speech.get("dt", 0.04),
            [value / 99.0 for value in speech.get("env", [])]
        )

    if message.get("speech_stop"):
        model.speech_stop()

    if "emotion" in message:
        model.set_emotion(message["emotion"], now)

    if "mood" in message:
        model.set_mood(message["mood"])

    if message.get("quit"):
        model.close(now)


def run(
    cfg: dict,
    output=None,
    stdin_fd: int = 0
) -> int:

    try:

        if output is None:

            device = cfg.get("fb_device", "/dev/fb0")

            output = (
                BufferOutput()
                if device == "dummy"
                else FramebufferOutput(device)
            )

    except Exception as error:

        _warn(f"tela indisponível: {error}")

        return EXIT_NO_DISPLAY

    # Prioridade baixa: áudio e wake word vêm antes do desenho.
    try:
        os.nice(5)

    except OSError:
        pass

    model = FaceModel(cfg)

    renderer = FaceRenderer(
        output.width,
        output.height,
        _parse_color(cfg.get("color")) or (120, 225, 255)
    )

    backlight = (
        Backlight(float(cfg.get("asleep_backlight_percent", 10)))
        if cfg.get("backlight_dim", True)
        else None
    )

    if backlight is not None and backlight.path is None:
        backlight = None

    stop = {"signal": False}

    def _on_term(signum, frame):
        stop["signal"] = True

    signal.signal(signal.SIGTERM, _on_term)
    # Ctrl+C no terminal do Cosmo: quem encerra o rosto é o Cosmo.
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    os.set_blocking(stdin_fd, False)

    pending = b""
    eof = False
    last_full = 0.0

    try:

        output.flush(renderer.frame)

        while True:

            now = time.time()
            pose = model.update(now)

            rects = renderer.render(pose)

            if now - last_full >= FULL_REFRESH_SECONDS:
                output.flush(renderer.frame)
                last_full = now

            elif rects:
                output.flush(renderer.frame, rects)

            if backlight is not None:
                backlight.set_dim(
                    pose["sleep_state"] == ASLEEP
                    and model.closing_since is None
                )

            if model.finished:
                break

            # Espera o próximo quadro ou uma mensagem.
            deadline = now + model.frame_interval()

            while True:

                timeout = deadline - time.time()

                if timeout <= 0:
                    break

                if eof:
                    time.sleep(timeout)
                    break

                ready, _, _ = select.select([stdin_fd], [], [], timeout)

                if not ready:
                    break

                try:
                    chunk = os.read(stdin_fd, 65536)

                except BlockingIOError:
                    continue

                if not chunk:
                    eof = True
                    model.close()
                    continue

                pending += chunk

                *lines, pending = pending.split(b"\n")

                for line in lines:

                    if not line.strip():
                        continue

                    try:
                        _handle(model, json.loads(line), time.time())

                    except Exception as error:
                        _warn(f"mensagem ignorada: {error}")

                # Mensagem nova: desenha já (ex.: pulo da wake word).
                break

            if stop["signal"]:
                model.close()

    finally:

        if backlight is not None:
            backlight.set_dim(False)

        output.close(restore=bool(cfg.get("restore_console", True)))

    return 0


def main() -> int:

    try:
        cfg = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}

    except ValueError:
        cfg = {}

    try:
        return run(cfg)

    except Exception as error:

        _warn(f"falha no rosto: {error!r}")

        return 1


if __name__ == "__main__":

    sys.exit(main())
