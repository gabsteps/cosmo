"""
Rosto na tela (F3.12), sem tela: máquina de estados, ciclo de sono,
desenho num buffer e o processo filho com saída "dummy".

    python -m cosmo.tests.test_face
"""

import asyncio
import json
import random
import subprocess
import sys
import time

from cosmo.interfaces.face.face_model import (
    ASLEEP,
    AWAKE,
    DROWSY,
    FaceModel
)

from cosmo.interfaces.face.face_render import (
    FaceRenderer
)

from cosmo.interfaces.face.face_controller import (
    PACKAGE_PARENT,
    FaceController,
    speech_envelope
)


def _model(
    hour: int = 12,
    **cfg
) -> FaceModel:

    return FaceModel(
        cfg,
        now=0.0,
        rng=random.Random(1),
        hour_fn=lambda now: hour
    )


def _run(
    model: FaceModel,
    start: float,
    end: float,
    step: float = 0.04
) -> dict:

    t = start
    pose = model.update(t)

    while t < end:
        t += step
        pose = model.update(t)

    return pose


def test_sleep_cycle_day() -> None:

    model = _model(hour=12)

    _run(model, 0.0, 170.0, step=0.5)
    assert model.sleep_state == AWAKE

    _run(model, 170.0, 200.0, step=0.5)
    assert model.sleep_state == DROWSY

    pose = _run(model, 200.0, 610.0, step=0.5)
    assert model.sleep_state == ASLEEP
    assert pose["sh"] < 0.15, pose["sh"]
    assert pose["bright"] < 0.3, pose["bright"]
    assert model.frame_interval() > 1.0 / 10

    # Rosto visto pela câmera acorda.
    model.activity(610.0)
    pose = _run(model, 610.0, 612.0)
    assert model.sleep_state == AWAKE
    assert pose["bright"] > 0.8, pose["bright"]

    print("[OK] ciclo de sono de dia (3 min / 10 min) e acordar por presença")


def test_sleep_cycle_night() -> None:

    model = _model(hour=23)

    _run(model, 0.0, 55.0, step=0.5)
    assert model.sleep_state == AWAKE

    _run(model, 55.0, 65.0, step=0.5)
    assert model.sleep_state == DROWSY

    _run(model, 65.0, 185.0, step=0.5)
    assert model.sleep_state == ASLEEP

    # Wake word acorda e dá o pulo.
    model.set_mode("wake_detected", 185.0)
    assert model.sleep_state == AWAKE

    pose = _run(model, 185.0, 185.2, step=0.02)
    assert pose["yoff"] < -0.02, pose["yoff"]

    # Conversa longa não deixa dormir.
    model.set_mode("listening", 186.0)
    _run(model, 186.0, 900.0, step=0.5)
    assert model.sleep_state == AWAKE

    # Noite que passa da meia-noite (22h-7h).
    assert _model(hour=3).is_night(0.0)
    assert not _model(hour=7).is_night(0.0)
    assert not _model(hour=21).is_night(0.0)

    print("[OK] ciclo de sono à noite (1 min / 3 min), wake word e conversa")


def test_modes() -> None:

    model = _model()

    neutral = _run(model, 0.0, 1.0)

    model.set_mode("listening", 1.0)
    pose = _run(model, 1.0, 2.0)
    assert pose["sw"] > 1.04 and model.cur["sh"] > 1.1, pose

    model.set_mode("thinking", 2.0)
    pose = _run(model, 2.0, 3.0)
    assert pose["gy"] < -0.04, pose["gy"]
    assert abs(pose["gx"]) > 0.04, pose["gx"]

    model.set_mode("speaking", 3.0)
    model.speech(3.0, 0.04, [0.0] * 5 + [1.0] * 30 + [0.0] * 20)
    pose = _run(model, 3.0, 3.8)
    assert pose["mouth"] > 0.7, pose["mouth"]

    pose = _run(model, 3.8, 5.5)
    assert pose["mouth"] < 0.05, pose["mouth"]

    model.set_mode("idle", 5.5)
    pose = _run(model, 5.5, 7.0)
    assert pose["mouth"] < 0.05

    # Piscar acontece no idle.
    saw_blink = False
    t = 7.0

    while t < 20.0:
        t += 0.02
        if model.update(t)["sh"] < 0.5:
            saw_blink = True
            break

    assert saw_blink

    assert neutral["bright"] > 0.9

    print("[OK] ouvindo, pensando, falando (boca pelo envelope) e piscar")


def test_close() -> None:

    model = _model()
    _run(model, 0.0, 1.0)

    model.close(1.0)
    pose = _run(model, 1.0, 2.0)

    assert model.finished
    assert pose["sh"] < 0.1 and pose["bright"] < 0.05, pose

    print("[OK] desligamento fecha os olhos e apaga")


def test_render() -> None:

    renderer = FaceRenderer(1366, 768)
    model = _model()

    pose = _run(model, 0.0, 1.0)
    rects = renderer.render(pose)

    assert rects, "primeiro quadro sem regiões"
    awake_max = int(renderer.frame.max())
    awake_lit = int((renderer.frame[..., 1] > 100).sum())
    assert awake_max > 200 and awake_lit > 50000, (awake_max, awake_lit)

    # Pose igual: nada a redesenhar.
    assert renderer.render(dict(pose)) == []

    # Olhos ficam nos lados esquerdo e direito.
    left = renderer.frame[:, :683, 1].max()
    right = renderer.frame[:, 683:, 1].max()
    assert left > 200 and right > 200

    sleeper = _model()
    pose = _run(sleeper, 0.0, 700.0, step=0.5)
    renderer.render(pose)

    asleep_max = int(renderer.frame.max())
    asleep_lit = int((renderer.frame.max(axis=2) > 10).sum())
    assert asleep_max < 90, asleep_max
    assert asleep_lit < awake_lit / 4, (asleep_lit, awake_lit)

    # Moldura limpa (só fundo preto fora dos olhos).
    assert renderer.frame[:40].max() == 0

    print(
        f"[OK] render em buffer (acordado: pico {awake_max}, "
        f"{awake_lit} px; dormindo: pico {asleep_max}, {asleep_lit} px)"
    )


def test_envelope() -> None:

    import numpy as np

    rate = 22050
    t = np.arange(rate) / rate
    loud = (8000 * np.sin(2 * np.pi * 220 * t)).astype("<i2")
    quiet = np.zeros(rate // 2, dtype="<i2")

    env = speech_envelope(
        quiet.tobytes() + loud.tobytes(),
        rate
    )

    assert len(env) == 37, len(env)
    assert max(env[:10]) == 0
    assert min(env[15:]) > 80

    print("[OK] envelope de volume do PCM")


def test_process_dummy() -> None:

    cfg = {
        "fb_device": "dummy",
        "fps_awake": 25,
    }

    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "cosmo.interfaces.face.face_process",
            json.dumps(cfg),
        ],
        stdin=subprocess.PIPE,
        cwd=str(PACKAGE_PARENT),
    )

    for message in (
        {"mode": "wake_detected"},
        {"mode": "listening"},
        {"speech": {"t0": time.time(), "dt": 0.04, "env": [50] * 10}},
        "lixo que não é json",
        {"mode": "thinking"},
        {"quit": True},
    ):

        line = (
            message
            if isinstance(message, str)
            else json.dumps(message)
        )

        process.stdin.write(line.encode() + b"\n")
        process.stdin.flush()
        time.sleep(0.1)

    code = process.wait(timeout=5)
    assert code == 0, code

    # EOF no stdin (Cosmo morreu) também encerra.
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "cosmo.interfaces.face.face_process",
            json.dumps(cfg),
        ],
        stdin=subprocess.PIPE,
        cwd=str(PACKAGE_PARENT),
    )

    time.sleep(0.5)
    process.stdin.close()
    assert process.wait(timeout=5) == 0

    print("[OK] processo filho (dummy): mensagens, lixo, quit e EOF")


async def test_controller_failures() -> None:

    from cosmo.core.config.settings_manager import (
        config
    )

    from cosmo.core.runtime.runtime_state import (
        runtime_state
    )

    original = config.data.get("face")

    try:

        # Desligado: nada de processo, ganchos viram no-op.
        config.data["face"] = {"enabled": False}
        controller = FaceController()
        assert controller.start() is False
        controller.on_mode("listening")
        controller.speech_started(b"\x00\x10" * 4000, 16000)
        controller.speech_stopped()
        await controller.close()

        # Sem tela: o filho sai com 3, o Cosmo só registra um WARNING.
        config.data["face"] = {
            "enabled": True,
            "fb_device": "/dev/nao-existe-fb9",
        }
        controller = FaceController()
        assert controller.start() is True
        await asyncio.sleep(2.5)
        assert controller.is_alive() is False
        assert controller._dead_logged
        assert controller._send({"mode": "idle"}) is False
        runtime_state.set_idle()
        await controller.close()

        # Dummy: modos pelo listener do runtime e fim limpo.
        config.data["face"] = {
            "enabled": True,
            "fb_device": "dummy",
        }
        controller = FaceController()
        assert controller.start() is True
        runtime_state.set_wake_detected()
        runtime_state.set_listening()
        controller.speech_started(b"\x00\x10" * 8000, 16000)
        controller.speech_stopped()
        runtime_state.set_idle()
        await asyncio.sleep(0.3)
        assert controller.is_alive()
        process = controller.process
        started = time.monotonic()
        await controller.close()
        assert process.returncode == 0, process.returncode
        assert time.monotonic() - started < 2.0

    finally:

        config.data["face"] = original

    print("[OK] controlador: desligado, sem tela (WARNING) e dummy com fim limpo")


def main() -> None:

    test_sleep_cycle_day()
    test_sleep_cycle_night()
    test_modes()
    test_close()
    test_render()
    test_envelope()
    test_process_dummy()
    asyncio.run(test_controller_failures())

    print("[TEST] rosto F3.12 OK")


if __name__ == "__main__":
    main()
