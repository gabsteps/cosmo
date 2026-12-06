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


def _eye_stats(frame, x0, x1):

    """Pixels acesos, altura e topo do olho na faixa de colunas."""

    # Só a faixa dos olhos (a boca fica abaixo da linha 525).
    lit = frame[:525, x0:x1, 1] > 100
    rows = lit.any(axis=1).nonzero()[0]
    cols = lit.any(axis=0).nonzero()[0]

    if not len(rows):
        return 0, 0, 0, 0, 0

    return (
        int(lit.sum()),
        int(rows[-1] - rows[0]),
        int(rows[0]),
        int(cols[0] + x0),
        int(cols[-1] + x0),
    )


def _emotion_frame(emotion: str):

    model = _model()
    model.next_blink = 1e9
    model.next_look = 1e9
    model.set_mode("speaking", 0.0)
    model.set_emotion(emotion, 0.0)
    pose = _run(model, 0.0, 1.5)

    renderer = FaceRenderer(1366, 768)
    renderer.render(pose)

    return renderer.frame, pose


def test_emotions() -> None:

    """F1.6: expressões da resposta (render em buffer)."""

    import numpy as np

    neutral, _ = _emotion_frame("neutro")
    n_left = _eye_stats(neutral, 0, 683)
    n_right = _eye_stats(neutral, 683, 1366)

    # Olho em quadrantes: canto interno x externo (só a metade de cima).
    def top_half_corners(frame, left_eye=True):
        x0, x1 = (0, 683) if left_eye else (683, 1366)
        _, _, top, c0, c1 = _eye_stats(frame, x0, x1)
        mid = (c0 + c1) // 2
        band = frame[top: top + 60, :, 1] > 100
        left_part = int(band[:, c0:mid].sum())
        right_part = int(band[:, mid:c1].sum())
        # Olho esquerdo: o canto interno fica à direita.
        return (right_part, left_part) if left_eye else (left_part, right_part)

    feliz, pose = _emotion_frame("feliz")
    f_left = _eye_stats(feliz, 0, 683)
    assert pose["arc"] > 0.9, pose
    assert f_left[0] < n_left[0] * 0.6, (f_left, n_left)
    # Arco: o centro do olho fica vazio embaixo ("^").
    cx = (f_left[3] + f_left[4]) // 2
    column = feliz[:525, cx, 1] > 100
    assert column.sum() < n_left[1] * 0.5, column.sum()

    curioso, _ = _emotion_frame("curioso")
    c_left = _eye_stats(curioso, 0, 683)
    c_right = _eye_stats(curioso, 683, 1366)
    assert c_right[1] > c_left[1] * 1.2, (c_left, c_right)

    surpreso, _ = _emotion_frame("surpreso")
    s_left = _eye_stats(surpreso, 0, 683)
    assert s_left[1] > n_left[1] * 1.2 and s_left[0] > n_left[0] * 1.3, (s_left, n_left)

    triste, _ = _emotion_frame("triste")
    inner, outer = top_half_corners(triste, left_eye=True)
    assert outer < inner * 0.8, ("triste: canto externo caído", inner, outer)

    bravo, _ = _emotion_frame("bravo")
    inner, outer = top_half_corners(bravo, left_eye=True)
    assert inner < outer * 0.8, ("bravo: canto interno caído", inner, outer)

    sem_graca, _ = _emotion_frame("sem_graca")
    g_left = _eye_stats(sem_graca, 0, 683)
    assert g_left[3] > n_left[3] + 40, ("olhar de lado", g_left, n_left)
    assert g_left[0] < n_left[0] * 0.8, ("olhos menores", g_left, n_left)

    sono, pose = _emotion_frame("sonolento")
    z_left = _eye_stats(sono, 0, 683)
    assert pose["lid_top"] > 0.3 and z_left[1] < n_left[1] * 0.75, (pose, z_left)

    assert np.array_equal(n_left[:2], n_right[:2]) or abs(n_left[0] - n_right[0]) < 200

    # Dura a fala + emotion_hold_seconds; novo turno limpa na hora.
    model = _model(emotion_hold_seconds=3)
    model.set_mode("speaking", 0.0)
    model.set_emotion("feliz", 0.0)
    _run(model, 0.0, 10.0)
    assert model.active_emotion(10.0) == "feliz", "vale a fala inteira"
    model.set_mode("follow_up", 10.0)
    _run(model, 10.0, 12.0)
    assert model.active_emotion(12.0) == "feliz"
    pose = _run(model, 12.0, 14.0)
    assert model.active_emotion(14.0) is None and pose["arc"] < 0.05, pose

    model.set_mode("speaking", 20.0)
    model.set_emotion("bravo", 20.0)
    model.set_mode("listening", 21.0)
    assert model.active_emotion(21.0) is None, "novo turno limpa a emoção"

    model.set_emotion("xpto", 22.0)
    assert model.emotion is None, "emoção desconhecida = neutro"

    print("[OK] expressões: feliz, curioso, surpreso, triste, sem_graca, bravo, sonolento")


def main() -> None:

    test_sleep_cycle_day()
    test_sleep_cycle_night()
    test_modes()
    test_close()
    test_render()
    test_envelope()
    test_emotions()
    test_process_dummy()
    asyncio.run(test_controller_failures())

    print("[TEST] rosto F3.12 OK")


if __name__ == "__main__":
    main()
