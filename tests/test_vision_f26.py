"""
F2.6 (câmera contínua) + F2.5 (presença): diferença de frames, histerese
do person_appeared/person_left, falso positivo isolado, escuro -> unknown,
cadência do Haar, snapshot e eventos só nas transições.

Não abre a câmera real: cv2.VideoCapture vira uma câmera falsa com frames
sintéticos e o FaceDetector é trocado por um roteiro.

Rodar a partir do diretório pai do pacote:
    python -m cosmo.tests.test_vision_f26
"""

import asyncio
import tempfile
from pathlib import Path

import cv2
import numpy as np

import cosmo.vision.camera.camera_manager as camera_module
import cosmo.vision.vision_stream as stream_module

from cosmo.core.events.event_types import (
    PERSON_APPEARED,
    PERSON_LEFT,
    MOTION_DETECTED,
    VISION_FRAME_CAPTURED,
    PRESENCE_UNKNOWN as PRESENCE_UNKNOWN_EVENT,
    PRESENCE_RESTORED,
)

from cosmo.vision.camera.camera_manager import (
    CameraManager,
)

from cosmo.vision.camera.frame_store import (
    frame_store
)

from cosmo.vision.detection.face_detector import (
    face_detector
)

from cosmo.vision.presence import (
    PresenceTracker,
    PRESENCE_ABSENT,
    PRESENCE_PRESENT,
    PRESENCE_UNKNOWN,
)

from cosmo.vision.vision_stream import (
    VisionStream,
)


# =========================
# FRAMES SINTÉTICOS
# =========================

_BACKGROUND = cv2.cvtColor(
    np.random.default_rng(3).integers(
        60,
        200,
        size=(480, 640),
        dtype=np.uint8
    ),
    cv2.COLOR_GRAY2BGR
)


def static_frame():

    return _BACKGROUND.copy()


def block_frame(
    x: int
):

    frame = _BACKGROUND.copy()

    cv2.rectangle(
        frame,
        (x, 180),
        (x + 80, 300),
        (255, 255, 255),
        -1
    )

    return frame


def bright_shift_frame():

    # Troca de luz: o quadro inteiro muda de uma vez.
    return cv2.add(
        _BACKGROUND,
        np.full_like(_BACKGROUND, 50)
    )


def black_frame():

    return np.zeros(
        (480, 640, 3),
        dtype=np.uint8
    )


class FakeCapture:

    opened = 0
    released = 0
    reads = 0
    frames = []
    fail_opens = 0

    def __init__(
        self,
        index
    ):

        FakeCapture.opened += 1
        self._open = True

        # Câmera ocupada: as próximas `fail_opens` aberturas falham.
        if FakeCapture.fail_opens > 0:

            FakeCapture.fail_opens -= 1
            self._open = False

    def isOpened(self):

        return self._open

    def set(self, prop, value):

        return True

    def grab(self):

        return True

    def read(self):

        FakeCapture.reads += 1

        if FakeCapture.frames:

            return True, FakeCapture.frames.pop(0)()

        return True, static_frame()

    def release(self):

        FakeCapture.released += 1
        self._open = False


class ScriptedDetector:

    """face_count pelo roteiro (padrão 0); conta chamadas."""

    def __init__(self):

        self.calls = 0
        self.script = []
        self.kwargs = []

    def detect(
        self,
        frame,
        image_metrics=None,
        **kwargs
    ):

        self.calls += 1
        self.kwargs.append(kwargs)

        count = self.script.pop(0) if self.script else 0

        return {
            "enabled": True,
            "detection_ready": True,
            "skipped": False,
            "skip_reason": None,
            "face_detected": count > 0,
            "face_count": count,
            "faces": [],
            "largest_face": None,
            "last_error": None,
        }


class Clock:

    def __init__(self, now=1000.0):

        self.now = now

    def __call__(self):

        return self.now


class Env:

    """Câmera falsa + detector roteirizado + stream com relógio falso."""

    def __init__(self, warmup: bool = True):

        self.warmup = warmup

    def __enter__(self):

        self.tmp = tempfile.TemporaryDirectory()
        tmpdir = Path(self.tmp.name)

        self._orig_capture = camera_module.cv2.VideoCapture
        self._orig_detector = camera_module.face_detector

        FakeCapture.opened = 0
        FakeCapture.released = 0
        FakeCapture.reads = 0
        FakeCapture.frames = []
        FakeCapture.fail_opens = 0

        self.detector = ScriptedDetector()

        camera_module.cv2.VideoCapture = FakeCapture
        camera_module.face_detector = self.detector

        frame_store.last_frame = None
        frame_store.last_snapshot_path = None
        frame_store.last_dark_snapshot_path = None

        camera = CameraManager()
        camera.snapshot_path = str(tmpdir / "latest.jpg")
        camera.dark_snapshot_path = str(tmpdir / "latest_dark.jpg")
        camera.camera_open_retry_delay = 0
        camera.frame_flush_delay = 0
        camera.warmup_frames = 1

        self.camera = camera
        self.clock = Clock()
        self.wall = Clock(1_700_000_000.0)

        # O backoff da reabertura por frames pretos anda com o relógio falso.
        camera._monotonic = self.clock

        self.stream = VisionStream(
            camera=camera,
            clock=self.clock,
            wall_clock=self.wall
        )

        # Valores do pedido, independentes do settings.yaml.
        self.stream.stream_fps = 4.0
        self.stream.face_fps_active = 2.0
        self.stream.face_fps_idle = 0.5
        self.stream.snapshot_interval = 1.0
        self.stream.frame_event_interval = 10.0

        assert camera.start()

        if self.warmup:

            # Boot: 3 análises claras tiram a presença de "unknown".
            events = self.run_for(3.0, static_frame, dt=1.0)
            assert presence_names(events) == [PRESENCE_RESTORED], events
            self.stream._last_frame_event = None
            self.detector.calls = 0
            self.detector.kwargs = []

        return self

    def run_for(
        self,
        seconds: float,
        frame_fn=None,
        dt: float = 0.25
    ) -> list:

        """Roda ticks por `seconds` simulados; devolve os eventos."""

        events = []
        end = self.clock.now + seconds

        while self.clock.now < end:

            if frame_fn is not None:

                FakeCapture.frames.append(frame_fn)

            result = self.stream.step()

            assert result["ok"], result

            events.extend(result["events"])

            self.clock.now += dt
            self.wall.now += dt

        return events

    def __exit__(self, *exc):

        try:

            self.camera.stop()

        finally:

            camera_module.cv2.VideoCapture = self._orig_capture
            camera_module.face_detector = self._orig_detector
            self.tmp.cleanup()

        return False


def names(events):

    return [name for name, _ in events]


def presence_names(events):

    return [
        name
        for name in names(events)
        if name != VISION_FRAME_CAPTURED
    ]


# =========================
# 1. PRESENÇA (lógica pura)
# =========================

def tracker():

    t = PresenceTracker(
        appear_hits=2,
        appear_window=4.0,
        appear_with_motion=True,
        leave_after=15.0,
        motion_cooldown=30.0,
        motion_hold=2.0,
        motion_confirm=1.0,
        wall_clock=lambda: 123.0
    )

    # Começa "unknown"; o primeiro frame claro restaura (absent).
    assert t.state == PRESENCE_UNKNOWN
    events = t.update(-100.0)
    assert events == [
        (PRESENCE_RESTORED, {"at": 123.0, "face_count": 0, "state": PRESENCE_ABSENT, "unknown_s": None})
    ], events

    return t


def test_isolated_false_positive():

    t = tracker()

    assert t.update(0.0, faces=1) == []
    # Próxima detecção (0,5 fps parado) vem 2 s depois e não acha nada.
    assert t.update(2.0, faces=0) == []
    assert t.update(4.0, faces=0) == []
    # Outro falso positivo isolado, longe da janela do primeiro.
    assert t.update(10.0, faces=1) == []
    assert t.update(12.5, faces=0) == []

    assert t.state == PRESENCE_ABSENT
    assert t.appeared_count == 0

    print("falso positivo isolado não gera person_appeared: ok")


def test_appeared_hysteresis():

    t = tracker()

    assert t.update(0.0, faces=1) == []
    events = t.update(0.5, faces=2)

    assert names(events) == [PERSON_APPEARED], events
    payload = events[0][1]
    assert payload == {"at": 123.0, "face_count": 2}, payload
    assert t.state == PRESENCE_PRESENT

    # Continua vendo rosto: nada de evento por frame.
    for i in range(20):
        assert t.update(1.0 + i * 0.5, faces=1) == []

    print("person_appeared com 2 detecções em 2 s, uma vez só: ok")


def test_left_hysteresis_and_motion_keeps_alive():

    t = tracker()

    t.update(0.0, faces=1)
    t.update(0.5, faces=1)
    assert t.state == PRESENCE_PRESENT

    # Sem rosto, mas com movimento: a pessoa continua (virou de costas).
    for i in range(1, 30):
        assert t.update(0.5 + i, faces=0, motion=True) == []

    assert t.state == PRESENCE_PRESENT
    last_activity = 0.5 + 29

    # Parado e sem rosto: só sai depois de 15 s.
    assert t.update(last_activity + 14.0, faces=0) == []
    events = t.update(last_activity + 15.0, faces=0)

    assert names(events) == [PERSON_LEFT], events
    payload = events[0][1]
    assert payload["face_count"] == 0
    assert payload["at"] == 123.0
    assert payload["duration_s"] == round(last_activity + 15.0 - 0.5, 1)
    assert payload["reason"] == "idle"
    assert t.state == PRESENCE_ABSENT

    assert t.update(last_activity + 16.0, faces=0) == []

    print("person_left após 15 s sem rosto nem movimento, com duration_s: ok")


def test_motion_event_throttle():

    t = tracker()

    # Movimento curto (< motion_confirm) não vira evento.
    assert t.update(0.0, motion=True) == []
    assert t.update(0.5, motion=True) == []

    events = t.update(1.0, motion=True)
    assert names(events) == [MOTION_DETECTED], events
    assert events[0][1] == {"at": 123.0, "face_count": 0}

    # Movimento contínuo: no máximo 1 a cada 30 s.
    fired = []
    for i in range(1, 140):
        fired += t.update(1.0 + i * 0.25, motion=True)

    assert names(fired) == [MOTION_DETECTED], fired  # o de t=31

    # Rosto com movimento junto: confirma na hora (appeared, sem motion).
    t2 = tracker()
    t2.update(0.0, motion=True)
    assert names(t2.update(0.6, motion=True, faces=1)) == [PERSON_APPEARED]

    # Em presença ativa, movimento não gera evento.
    t3 = tracker()
    t3.update(0.0, faces=1)
    t3.update(0.5, faces=1)
    for i in range(100):
        assert t3.update(1.0 + i * 0.5, motion=True) == []

    print("motion_detected: confirmação, throttle 30 s, fora de presença: ok")


def test_dark_unknown():

    t = tracker()

    t.update(0.0, faces=1)
    t.update(0.5, faces=1)
    assert t.state == PRESENCE_PRESENT

    # Apagou a luz: um presence_unknown na entrada e mais nada (nem left)
    # pela noite toda.
    events = t.update(1.5, dark=True, motion=True, faces=0)
    assert events == [
        (PRESENCE_UNKNOWN_EVENT, {"at": 123.0, "face_count": 0, "previous": PRESENCE_PRESENT})
    ], events

    for i in range(2, 600):
        assert t.update(0.5 + i, dark=True, motion=True, faces=0) == []

    assert t.state == PRESENCE_UNKNOWN
    assert not t.wants_fast_face(700.0)

    # A luz voltou: só presence_restored (nem left, nem motion pela troca
    # de luz); recomeça de absent e só um rosto confirmado gera appeared.
    events = t.update(700.0, faces=0, motion=True)
    assert names(events) == [PRESENCE_RESTORED], events
    assert events[0][1]["state"] == PRESENCE_ABSENT
    assert events[0][1]["unknown_s"] == 698.5
    assert t.state == PRESENCE_ABSENT
    for i in range(1, 40):
        assert t.update(700.0 + i * 0.5, faces=0) == []
    assert t.update(721.0, faces=1) == []
    assert names(t.update(721.5, faces=1)) == [PERSON_APPEARED]

    # Ausente -> escuro -> claro: um presence_unknown, volta ausente.
    t2 = tracker()
    events = t2.update(1.0, dark=True)
    assert events[0][1]["previous"] == PRESENCE_ABSENT
    assert t2.update(2.0, dark=True) == []
    assert names(t2.update(3.0, faces=0)) == [PRESENCE_RESTORED]
    assert t2.state == PRESENCE_ABSENT

    print("escuro -> presence_unknown uma vez, sem eventos falsos na volta: ok")


def test_appear_rules_for_real_camera():

    # 2 rostos com 3,5 s de intervalo (Haar a 0,5 fps parado): confirma.
    t = tracker()
    assert t.update(0.0, faces=1) == []
    assert t.update(2.0, faces=0) == []
    assert names(t.update(3.5, faces=1)) == [PERSON_APPEARED]

    # Fora da janela de 4 s: não confirma.
    t = tracker()
    t.update(0.0, faces=1)
    assert t.update(4.5, faces=1) == []

    # 1 rosto com movimento nos últimos 2 s: confirma.
    t = tracker()
    t.update(0.0, motion=True)
    assert names(t.update(1.5, faces=1)) == [PERSON_APPEARED]

    # 1 rosto e movimento logo depois (candidato pendente): confirma.
    t = tracker()
    t.update(0.0, faces=1)
    assert names(t.update(0.25, motion=True)) == [PERSON_APPEARED]

    # 1 rosto sem movimento: não confirma; movimento velho não conta.
    t = tracker()
    t.update(0.0, motion=True)
    assert t.update(5.0, faces=1) == []

    # Desligado por config: só 2 rostos valem.
    t = tracker()
    t.appear_with_motion = False
    t.update(0.0, motion=True)
    assert t.update(0.5, motion=True, faces=1) == []

    print("appeared: 2 rostos em 4 s ou 1 rosto + movimento: ok")


def test_stream_boot_starts_unknown():

    with Env(warmup=False) as env:

        assert env.stream.presence.state == PRESENCE_UNKNOWN
        events = env.run_for(1.0, static_frame)
        assert presence_names(events) == [], events
        events = env.run_for(3.0, static_frame)
        assert presence_names(events) == [PRESENCE_RESTORED], events

    # Câmera preta desde o boot: fica unknown, sem evento nenhum.
    with Env(warmup=False) as env:

        events = env.run_for(30.0, black_frame, dt=1.0)
        assert presence_names(events) == [], events
        assert env.stream.presence.state == PRESENCE_UNKNOWN
        assert env.detector.calls == 0

    print("boot: unknown até 3 análises claras, presence_restored; preta: nada: ok")


def test_constant_motion_does_not_hold_presence_forever():

    t = tracker()

    t.update(0.0, faces=1)
    t.update(0.5, faces=1)
    assert t.state == PRESENCE_PRESENT

    # Ventilador/TV: movimento sem parar e nenhum rosto.
    fired = []
    now = 0.5
    while now < 0.5 + 179.5:
        now += 0.25
        fired += t.update(now, motion=True, faces=0 if int(now * 4) % 2 else None)

    assert fired == [], fired

    events = t.update(0.5 + 180.0, motion=True, faces=0)
    assert names(events) == [PERSON_LEFT], events
    assert events[0][1]["reason"] == "no_face"
    assert events[0][1]["duration_s"] == 180.0

    # Rosto visto de vez em quando renova o prazo.
    t2 = tracker()
    t2.update(0.0, faces=1)
    t2.update(0.5, faces=1)
    for i in range(1, 400):
        now = 0.5 + i
        assert t2.update(now, motion=True, faces=1 if i % 120 == 0 else 0) == []

    print("movimento constante sem rosto: person_left (no_face) após 180 s: ok")


# =========================
# 2. STREAM (câmera falsa)
# =========================

def test_stream_motion_by_frame_difference():

    with Env() as env:

        env.stream.presence.motion_cooldown = 30.0

        # Cena parada: nenhuma diferença.
        events = env.run_for(5.0, static_frame)
        assert presence_names(events) == [], events
        assert env.stream.last_motion_ratio == 0.0

        # Troca de luz no quadro inteiro: não é movimento.
        FakeCapture.frames.append(bright_shift_frame)
        env.stream.step()
        assert env.stream.last_motion_ratio > env.stream.motion_max_ratio
        assert env.stream.presence.last_motion_at is None

        # Bloco andando: movimento -> motion_detected (sem rosto).
        position = {"x": 40}

        def moving():

            position["x"] += 25
            return block_frame(position["x"] % 500)

        events = env.run_for(3.0, moving)

        assert presence_names(events) == [MOTION_DETECTED], events
        assert env.stream.presence.state == PRESENCE_ABSENT

    print("stream: diferença de frames detecta movimento, ignora troca de luz: ok")


def test_stream_face_cadence_and_appeared():

    with Env() as env:

        # Parado e sem ninguém: Haar a ~0,5 fps (20 s -> ~10 checagens).
        env.run_for(20.0, static_frame)
        idle_calls = env.detector.calls
        assert 9 <= idle_calls <= 12, idle_calls
        assert env.stream.frames >= 75, env.stream.frames

        kwargs = env.detector.kwargs[0]
        assert kwargs["detect_scale"] == env.stream.face_detect_scale
        assert kwargs["verbose"] is False
        assert kwargs["allow_blurred"] is True
        assert kwargs["min_size"] == env.stream.face_min_size

        # Rosto aparece: depois do primeiro acerto o Haar acelera e o
        # segundo acerto confirma a presença.
        env.detector.script = [1] * 40
        events = env.run_for(3.0, static_frame)

        assert presence_names(events) == [PERSON_APPEARED], events
        assert env.stream.presence.state == PRESENCE_PRESENT

        # Presença ativa: ~2 fps (10 s -> ~20 checagens).
        before = env.detector.calls
        events = env.run_for(10.0, static_frame)
        active_calls = env.detector.calls - before
        assert 18 <= active_calls <= 23, active_calls
        assert presence_names(events) == [], events

        # Some: person_left depois de ~15 s sem rosto nem movimento.
        env.detector.script = []
        events = env.run_for(14.0, static_frame)
        assert presence_names(events) == [], events
        events = env.run_for(2.0, static_frame)
        assert presence_names(events) == [PERSON_LEFT], events
        assert events[-1][1]["duration_s"] > 20

    print("stream: Haar 0,5 fps parado / 2 fps ativo, appeared e left: ok")


def test_stream_isolated_false_positive():

    with Env() as env:

        env.run_for(4.0, static_frame)

        # Um acerto e depois nada (falso positivo isolado).
        env.detector.script = [1, 0, 0, 0, 0, 0]
        events = env.run_for(10.0, static_frame)

        assert presence_names(events) == [], events
        assert env.stream.presence.state == PRESENCE_ABSENT

    print("stream: falso positivo isolado não dispara: ok")


def test_stream_dark_is_unknown_without_events():

    with Env() as env:

        env.detector.script = [1, 1]
        events = env.run_for(3.0, static_frame)
        assert presence_names(events) == [PERSON_APPEARED]

        calls_before = env.detector.calls

        # Lente coberta/quarto no breu por 10 min simulados.
        events = env.run_for(600.0, black_frame, dt=1.0)

        assert presence_names(events) == [PRESENCE_UNKNOWN_EVENT], events
        assert env.stream.presence.state == PRESENCE_UNKNOWN
        assert env.detector.calls == calls_before, "Haar rodou no escuro"
        assert env.stream.next_delay(True, 0.0) == 1.0, "fps no escuro"

        # O vigia de pretos reabre com backoff (não em loop).
        # 600 s: reabre em 0, +60, +180, +420 (60 -> 120 -> 240 -> 480).
        assert env.camera.camera_reopen_count == 4, (
            env.camera.camera_reopen_count
        )

        # latest.jpg (WebUI) não é sobrescrito por frame preto.
        assert frame_store.last_dark_snapshot_path == env.camera.dark_snapshot_path

        # A luz volta com ninguém à vista: só presence_restored (sem
        # motion falso nem left).
        events = env.run_for(20.0, static_frame)
        assert presence_names(events) == [PRESENCE_RESTORED], events
        assert env.stream.presence.state == PRESENCE_ABSENT

        # Rosto confirmado depois da luz: person_appeared novo.
        env.detector.script = [1] * 10
        events = env.run_for(3.0, static_frame)
        assert presence_names(events) == [PERSON_APPEARED], events

    print("stream: escuro -> presence_unknown uma vez, sem Haar, backoff preservado: ok")


def test_stream_twilight_hysteresis():

    with Env() as env:

        env.detector.script = [1, 1]
        events = env.run_for(3.0, static_frame)
        assert presence_names(events) == [PERSON_APPEARED]

        # Crepúsculo: análise oscila escuro/claro (e 2 escuros, 1 claro).
        pattern = [black_frame, static_frame] * 15 + (
            [black_frame, black_frame, static_frame] * 5
        )
        events = []
        for frame_fn in pattern:
            events += env.run_for(1.0, frame_fn, dt=1.0)

        assert PRESENCE_UNKNOWN_EVENT not in names(events), events
        assert env.stream.presence.state != PRESENCE_UNKNOWN

        # 3 análises escuras seguidas: entra no escuro uma vez.
        events = env.run_for(3.0, black_frame, dt=1.0)
        assert presence_names(events) == [PRESENCE_UNKNOWN_EVENT], events

        # Oscila de novo, agora com rosto nos frames claros: continua
        # unknown, sem rajada de appeared.
        env.detector.script = [1] * 50
        events = []
        for frame_fn in [static_frame, static_frame, black_frame] * 10:
            events += env.run_for(1.0, frame_fn, dt=1.0)

        assert presence_names(events) == [], events
        assert env.stream.presence.state == PRESENCE_UNKNOWN

        # 3 claras seguidas: sai do escuro (absent) e o rosto confirma.
        events = env.run_for(6.0, static_frame, dt=0.25)
        assert presence_names(events) == [PRESENCE_RESTORED, PERSON_APPEARED], events

    print("crepúsculo: escuro só com 3 análises seguidas (entrar e sair): ok")


def test_reopen_for_stream_single_attempt():

    import time

    with Env() as env:

        env.camera.release_for_stream()
        env.camera.camera_open_retry_delay = 1.0

        FakeCapture.opened = 0
        FakeCapture.fail_opens = 100

        started = time.monotonic()
        assert env.camera.reopen_for_stream() is False
        elapsed = time.monotonic() - started

        assert FakeCapture.opened == 1, FakeCapture.opened
        assert elapsed < 0.5, f"dormiu com o lock preso: {elapsed:.2f}s"

        FakeCapture.fail_opens = 0
        assert env.camera.reopen_for_stream() is True

    print("reopen_for_stream: 1 tentativa, sem sleep: ok")


def test_stream_snapshot_cadence_and_frame_event():

    with Env() as env:

        events = env.run_for(25.0, static_frame)

        frame_events = [
            payload
            for name, payload in events
            if name == VISION_FRAME_CAPTURED
        ]

        # Snapshot a cada ~1 s; evento de frame só a cada 10 s (banco).
        assert len(frame_events) == 3, len(frame_events)
        assert Path(env.camera.snapshot_path).exists()
        assert frame_store.last_snapshot_path == env.camera.snapshot_path
        assert frame_events[0]["dark"] is False

        snap = env.stream.snapshot()
        assert snap["presence"]["state"] == PRESENCE_ABSENT
        assert snap["frames"] >= 95

    print("stream: latest.jpg ~1 s, vision_frame_captured a cada 10 s: ok")


def test_stop_blocks_reopen():

    with Env() as env:

        env.camera.stop()

        assert env.camera.reopen_for_stream() is False
        assert env.camera._maybe_reopen_camera() is False
        assert env.camera.read_stream_frame() is None
        assert env.stream.step()["ok"] is False
        assert env.camera.capture is None

        assert env.camera.start()
        assert env.camera.read_stream_frame() is not None

    print("stop(): stream e vigia de pretos não reabrem a câmera: ok")


def test_read_failures_backoff():

    with Env() as env:

        env.camera.capture.read = lambda: (False, None)

        for _ in range(3):
            assert env.stream.step()["ok"] is False

        # 3 falhas seguidas: câmera fechada para reabrir depois.
        assert env.camera.capture is None

        env.stream._fail_streak = 1
        assert env.stream.next_delay(False, 0) == 1.0
        env.stream._fail_streak = 4
        assert env.stream.next_delay(False, 0) == 8.0
        env.stream._fail_streak = 50
        assert env.stream.next_delay(False, 0) == 60.0

        # Próximo tick reabre (câmera falsa nova) e volta a ler.
        env.stream._fail_streak = 0
        assert env.stream.step()["ok"] is True

    print("falhas de leitura: fecha após 3, backoff 1..60 s, reabre: ok")


async def test_run_loop_emits_and_survives_errors():

    with Env() as env:

        emitted = []

        async def fake_emit(name, data=None, priority=None):

            emitted.append((name, data))

        original_emit = stream_module.async_event_bus.emit
        stream_module.async_event_bus.emit = fake_emit

        calls = {"n": 0}
        real_step = env.stream.step

        def flaky_step():

            calls["n"] += 1

            if calls["n"] == 2:
                raise RuntimeError("boom")

            if calls["n"] == 3:
                return {"ok": True, "events": [(PERSON_APPEARED, {"at": 1})]}

            return real_step()

        env.stream.step = flaky_step

        # Sem backoff real no teste.
        env.stream.next_delay = lambda ok, elapsed: 0.0

        stop_after = {"n": 0}

        def should_run():

            stop_after["n"] += 1
            return stop_after["n"] <= 5

        try:

            await env.stream.run(should_run)

        finally:

            stream_module.async_event_bus.emit = original_emit

        assert calls["n"] == 5, calls
        assert (PERSON_APPEARED, {"at": 1}) in emitted, emitted
        assert env.stream.running is False

    print("run(): emite eventos, erro num tick não derruba o loop: ok")


async def test_initial_open_failure_retries_with_backoff():

    import time

    import cosmo.vision.vision_auto_capture as auto_module
    import cosmo.vision.vision_manager as manager_module

    with Env(warmup=False) as env:

        env.camera.stop()

        # Abertura inicial (5 tentativas) e a 1ª reabertura (1 tentativa)
        # falham; a 2ª reabertura consegue (câmera ocupada por um restart).
        FakeCapture.opened = 0
        FakeCapture.fail_opens = 6

        manager = manager_module.vision_manager

        emitted = []

        async def fake_emit(name, data=None, priority=None):

            emitted.append(name)

        saved = (
            manager.camera_manager,
            manager.auto_capture,
            auto_module.vision_stream,
            manager_module.async_event_bus.emit,
            stream_module.async_event_bus.emit,
        )

        manager.camera_manager = env.camera
        manager.auto_capture = True
        auto_module.vision_stream = env.stream
        manager_module.async_event_bus.emit = fake_emit
        stream_module.async_event_bus.emit = fake_emit

        auto = auto_module.VisionAutoCapture()

        try:

            started = time.monotonic()
            task = asyncio.create_task(auto.start())

            while env.stream.frames < 1:

                assert time.monotonic() - started < 15, "não reabriu"
                assert not task.done(), "auto_capture desistiu"

                await asyncio.sleep(0.05)

            waited = time.monotonic() - started

            # Espera 1 s antes da 1ª reabertura e 2 s antes da 2ª.
            assert 2.8 <= waited < 6, waited
            assert FakeCapture.opened == 7, FakeCapture.opened
            assert env.camera.active
            assert "vision_error" in emitted, emitted

            await auto.stop()
            await asyncio.wait_for(task, 5)

            assert env.camera.capture is None, "shutdown não fechou a câmera"

        finally:

            (
                manager.camera_manager,
                manager.auto_capture,
                auto_module.vision_stream,
                manager_module.async_event_bus.emit,
                stream_module.async_event_bus.emit,
            ) = saved

    print(f"abertura inicial falhou: reabriu com espera 1 -> 2 s ({waited:.1f}s), stop fecha: ok")


# =========================
# 3. FACE DETECTOR REDUZIDO
# =========================

def test_face_detector_scaled_detection():

    class FakeClassifier:

        def __init__(self):

            self.calls = []

        def detectMultiScale(self, gray, scaleFactor, minNeighbors, minSize):

            self.calls.append((gray.shape, scaleFactor, minSize))
            return [(50, 40, 60, 60)]

    fake = FakeClassifier()
    original = face_detector.classifier
    original_eyes = face_detector.eye_validation_enabled
    original_backend = face_detector.backend

    # Caminho do Haar (fallback sem o YuNet, F4.1).
    face_detector.backend = "haar"
    face_detector.classifier = fake
    face_detector.eye_validation_enabled = False

    try:

        frame = static_frame()
        metrics = {
            "image_quality": "ok",
            "brightness_mean": 130.0,
            "dark_ratio": 0.0,
            "blur_score": 500.0,
        }

        result = face_detector.detect(
            frame,
            image_metrics=metrics,
            detect_scale=0.5,
            scale_factor=1.1,
            verbose=False
        )

        shape, factor, min_size = fake.calls[-1]
        assert shape == (240, 320), shape
        assert factor == 1.1
        assert min_size[0] == max(int(round(face_detector.min_size * 0.5)), 1)

        face = result["raw_faces"][0]
        assert (face["x"], face["y"], face["width"], face["height"]) == (
            100, 80, 120, 120
        ), face
        assert result["face_count"] == 1, result

        # Câmera contínua: blur baixo não bloqueia e o rosto mínimo menor
        # vale só nesta chamada.
        blurred = dict(metrics, image_quality="blurred", blur_score=20.0)
        assert face_detector.detect(frame, image_metrics=blurred)["skipped"]
        result = face_detector.detect(
            frame,
            image_metrics=blurred,
            detect_scale=0.625,
            verbose=False,
            allow_blurred=True,
            min_size=40,
            min_area_ratio=0.005
        )
        assert not result["skipped"], result
        shape, _, min_size = fake.calls[-1]
        assert shape == (300, 400), shape
        assert min_size == (25, 25), min_size

        # Sem detect_scale: comportamento antigo (frame inteiro).
        face_detector.detect(frame, image_metrics=metrics)
        shape, factor, _ = fake.calls[-1]
        assert shape == (480, 640)
        assert factor == face_detector.scale_factor

    finally:

        face_detector.classifier = original
        face_detector.eye_validation_enabled = original_eyes
        face_detector.backend = original_backend

    print("FaceDetector: Haar em 320x240, retângulos de volta a 640x480: ok")


async def main():

    test_isolated_false_positive()
    test_appeared_hysteresis()
    test_left_hysteresis_and_motion_keeps_alive()
    test_motion_event_throttle()
    test_dark_unknown()
    test_appear_rules_for_real_camera()
    test_constant_motion_does_not_hold_presence_forever()
    test_stream_boot_starts_unknown()
    test_stream_motion_by_frame_difference()
    test_stream_face_cadence_and_appeared()
    test_stream_isolated_false_positive()
    test_stream_dark_is_unknown_without_events()
    test_stream_twilight_hysteresis()
    test_reopen_for_stream_single_attempt()
    test_stream_snapshot_cadence_and_frame_event()
    test_stop_blocks_reopen()
    test_read_failures_backoff()
    await test_run_loop_emits_and_survives_errors()
    await test_initial_open_failure_retries_with_backoff()
    test_face_detector_scaled_detection()

    print("test_vision_f26: OK")


if __name__ == "__main__":
    asyncio.run(main())
