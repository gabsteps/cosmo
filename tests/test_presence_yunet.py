"""
Presença revista com o YuNet (bug: quem passa ou para na frente não era
detectado): movimento de pouco contraste, 1 rosto forte basta para
chegar, rosto fraco e movimento pequeno seguram quem já está, cadência
rápida com rosto recente. Saída mantida.

Sem câmera real: câmera falsa e detector roteirizado do test_vision_f26.

Rodar a partir do diretório pai do pacote:
    python -m cosmo.tests.test_presence_yunet
"""

import cv2
import numpy as np

import cosmo.vision.camera.camera_manager as camera_module

from cosmo.core.events.event_types import (
    MOTION_DETECTED,
    PERSON_APPEARED,
    PERSON_LEFT,
)

from cosmo.vision.presence import (
    PRESENCE_ABSENT,
    PRESENCE_PRESENT,
    PresenceTracker,
)

from cosmo.tests.test_vision_f26 import (
    _BACKGROUND,
    Env,
    FakeCapture,
    presence_names,
    static_frame,
)


def tracker():

    t = PresenceTracker(
        appear_hits=2,
        appear_window=3.0,
        leave_after=15.0,
        motion_hold=2.0,
        max_without_face=180.0,
        wall_clock=lambda: 1.0,
    )

    t.update(0.0)  # sai do "unknown"
    assert t.state == PRESENCE_ABSENT

    return t


def names(events):

    return [name for name, _ in events]


def test_tracker_rules():

    # 1 rosto forte: chega na hora, sem movimento.
    t = tracker()
    assert names(t.update(1.0, faces=1, strong=True)) == [PERSON_APPEARED]

    # 1 rosto normal sozinho: não chega; 2 em 3 s chega.
    t = tracker()
    assert t.update(1.0, faces=1) == []
    assert names(t.update(2.5, faces=1)) == [PERSON_APPEARED]

    # 2 rostos com mais de 3 s entre eles: não chega.
    t = tracker()
    t.update(1.0, faces=1)
    assert t.update(4.5, faces=1) == []

    # Rosto fraco: não chega, mas pede a cadência rápida por 5 s.
    t = tracker()
    assert t.update(1.0, faces=0, weak_faces=1) == []
    assert t.state == PRESENCE_ABSENT
    assert t.wants_fast_face(5.0) and not t.wants_fast_face(7.0)

    # Presente: rosto fraco segura além dos 15 s.
    t = tracker()
    t.update(1.0, faces=1, strong=True)
    for now in range(5, 60, 5):
        assert t.update(float(now), faces=0, weak_faces=1) == []
    assert t.state == PRESENCE_PRESENT

    # Presente: movimento pequeno (keepalive) segura sem rosto...
    t = tracker()
    t.update(1.0, faces=1, strong=True)
    for now in range(5, 100, 5):
        assert t.update(float(now), faces=0, keepalive=True) == []
    assert t.state == PRESENCE_PRESENT

    # ...mas não para sempre (max_without_face = 180 s).
    events = []
    for now in range(100, 200, 5):
        events += t.update(float(now), faces=0, keepalive=True)
    assert names(events) == [PERSON_LEFT]
    assert events[0][1]["reason"] == "no_face"

    # Saída mantida: 15 s sem nada.
    t = tracker()
    t.update(1.0, faces=1, strong=True)
    assert t.update(10.0, faces=0) == []
    assert names(t.update(16.5, faces=0)) == [PERSON_LEFT]

    # keepalive não faz ninguém chegar.
    t = tracker()
    for now in range(1, 30):
        assert t.update(float(now), faces=0, keepalive=True) == []

    print(
        "presença: 1 rosto forte chega, 2 em 3 s, fraco/keepalive seguram, saída igual: ok"
    )


class Detector:
    """Roteiro de (face_count, weak, best_confidence)."""

    def __init__(self):

        self.script = []
        self.calls = 0

    def detect(self, frame, image_metrics=None, **kwargs):

        self.calls += 1
        faces, weak, best = self.script.pop(0) if self.script else (0, 0, 0.0)

        return {
            "enabled": True,
            "detection_ready": True,
            "skipped": False,
            "skip_reason": None,
            "face_detected": faces > 0,
            "face_count": faces,
            "weak_face_count": weak,
            "best_confidence": best,
            "faces": [],
            "largest_face": None,
            "last_error": None,
        }


def low_contrast_block(x: int):
    """Pessoa de roupa parecida com o fundo: diferença de ~20 níveis."""

    frame = _BACKGROUND.astype(np.int16)
    frame[150:330, x : x + 90] += 20

    return np.clip(frame, 0, 255).astype(np.uint8)


def test_stream_motion_and_strong_face():

    with Env() as env:
        stream = env.stream
        detector = Detector()
        camera_module.face_detector = detector
        stream.identity = None

        # Valores novos (independentes do settings.yaml).
        stream.motion_pixel_threshold = 15
        stream.motion_keepalive_ratio = 0.003
        stream.presence_strong_score = 0.85
        stream.face_fps_active = 2.0
        stream.face_fps_idle = 1.0

        # Ruído do sensor (+-6, como na câmera real): nada de movimento.
        rng = np.random.default_rng(7)

        def noisy():
            noise = rng.integers(-6, 7, size=_BACKGROUND.shape, dtype=np.int16)
            return np.clip(_BACKGROUND.astype(np.int16) + noise, 0, 255).astype(
                np.uint8
            )

        events = env.run_for(5.0, noisy)
        assert presence_names(events) == [], events
        assert stream.presence.last_motion_at is None

        # Quem passa com pouco contraste: com o limiar antigo (25) não
        # era movimento; com 15 é.
        position = {"x": 40}

        def moving():
            position["x"] += 30
            return low_contrast_block(position["x"] % 500)

        stream.motion_pixel_threshold = 25
        env.run_for(3.0, moving)
        assert stream.presence.last_motion_at is None, "limiar 25 já via?"

        stream.motion_pixel_threshold = 15
        events = env.run_for(3.0, moving)
        assert MOTION_DETECTED in presence_names(events), events

    with Env() as env:
        stream = env.stream
        detector = Detector()
        camera_module.face_detector = detector
        stream.identity = None
        stream.presence_strong_score = 0.85

        # Parado (sem movimento) com 1 rosto forte: chega no 1º check.
        stream.face_fps_idle = 1.0
        stream._last_face_check = None
        detector.script = [(1, 0, 0.93)]
        events = env.run_for(1.0, static_frame)
        assert presence_names(events) == [PERSON_APPEARED], events

        # Sentado conversando: só rostos fracos por 40 s -> continua.
        detector.script = [(0, 1, 0.6)] * 200
        events = env.run_for(40.0, static_frame, dt=0.25)
        assert PERSON_LEFT not in presence_names(events)
        assert stream.presence.state == PRESENCE_PRESENT

        # Foi embora: 15 s sem nada -> saiu.
        detector.script = []
        events = env.run_for(20.0, static_frame)
        assert presence_names(events) == [PERSON_LEFT], events

    with Env() as env:
        stream = env.stream
        detector = Detector()
        camera_module.face_detector = detector
        stream.identity = None
        stream.face_fps_idle = 1.0
        stream._last_face_check = None

        # Rosto de score médio (0,8): 1 só não chega; 2 em 3 s chega.
        detector.script = [(1, 0, 0.8), (1, 0, 0.8)]
        events = env.run_for(4.0, static_frame)
        assert presence_names(events) == [PERSON_APPEARED], events

    print(
        "stream: ruído não é movimento, passagem de pouco contraste é, rosto forte chega, fraco segura: ok"
    )


def test_real_yunet_confidence():

    from pathlib import Path

    from cosmo.vision.detection.face_detector import face_detector

    demo = Path.home() / "staging" / "faces_test" / "sface_demo.jpg"

    if not demo.exists() or face_detector.backend != "yunet":
        print("YuNet real: pulado")
        return

    image = cv2.imread(str(demo))[:, :512]
    metrics = {
        "image_quality": "ok",
        "brightness_mean": 120.0,
        "dark_ratio": 0.0,
        "blur_score": 200.0,
    }
    found = face_detector.detect(
        cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), image_metrics=metrics, verbose=False
    )

    assert found["face_count"] == 1 and found["best_confidence"] >= 0.85, found[
        "best_confidence"
    ]
    assert "weak_face_count" in found

    # Desfocado e escuro: o score cai, mas ainda aparece (forte ou fraco).
    blurred = cv2.GaussianBlur(image, (0, 0), 3)
    dim = cv2.convertScaleAbs(blurred, alpha=0.45)
    found = face_detector.detect(
        cv2.cvtColor(dim, cv2.COLOR_BGR2GRAY), image_metrics=metrics, verbose=False
    )
    print(
        f"  escuro+desfocado: rostos={found['face_count']} fracos={found['weak_face_count']} best={found['best_confidence']}"
    )
    assert found["face_count"] + found["weak_face_count"] >= 1

    print("YuNet real: score no resultado, rosto fraco separado: ok")


def main():

    test_tracker_rules()
    test_stream_motion_and_strong_face()
    test_real_yunet_confidence()

    print("test_presence_yunet: OK")


if __name__ == "__main__":
    main()
