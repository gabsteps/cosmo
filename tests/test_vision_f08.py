"""
F0.8 (visão): limiar de blur configurável, vigia de frames pretos com
reabertura + backoff, snapshot preservado em frame escuro e captura/detecção
fora do event loop.

Não abre a câmera real: cv2.VideoCapture é trocado por uma câmera falsa
que devolve frames sintéticos (numpy).

Rodar a partir do diretório pai do pacote:
    python -m cosmo.tests.test_vision_f08
"""

import asyncio
import re
import logging
import tempfile
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.logger_manager import (
    logger
)

import cosmo.vision.analysis.vision_analyzer as analyzer_module
import cosmo.vision.camera.camera_manager as camera_module
import cosmo.vision.detection.face_detector as face_module
import cosmo.vision.vision_manager as vision_module

from cosmo.vision.analysis.vision_analyzer import (
    VisionAnalyzer,
    DEFAULT_BLUR_THRESHOLD
)

from cosmo.vision.camera.camera_manager import (
    CameraManager,
    CAMERA_STATE_BLACK,
    CAMERA_STATE_OK,
    CAMERA_STATE_DARK,
)

from cosmo.vision.camera.frame_store import (
    frame_store
)


# =========================
# FRAMES SINTÉTICOS
# =========================

def black_frame():

    return np.zeros(
        (480, 640, 3),
        dtype=np.uint8
    )


def textured_frame(
    seed: int = 1
):

    # Ruído em faixa média: brilho ~130, contraste alto, nitidez alta.
    rng = np.random.default_rng(
        seed
    )

    gray = rng.integers(
        60,
        200,
        size=(480, 640),
        dtype=np.uint8
    )

    return cv2.cvtColor(
        gray,
        cv2.COLOR_GRAY2BGR
    )


def frame_with_blur_score_between(
    low: float,
    high: float
):

    # Ruído suavizado por gaussiano até a variância do Laplaciano cair na
    # faixa da webcam real (66-79), mantendo brilho/contraste "ok".
    rng = np.random.default_rng(
        7
    )

    base = rng.integers(
        0,
        256,
        size=(480, 640),
        dtype=np.uint8
    )

    for sigma in np.arange(0.5, 6.0, 0.05):

        gray = cv2.GaussianBlur(
            base,
            (0, 0),
            float(sigma)
        )

        gray = cv2.normalize(
            gray,
            None,
            40,
            215,
            cv2.NORM_MINMAX
        )

        score = cv2.Laplacian(
            gray,
            cv2.CV_64F
        ).var()

        if low < score < high:

            return gray, float(score)

    raise AssertionError(
        "não consegui gerar frame na faixa de blur pedida"
    )


# =========================
# CÂMERA FALSA
# =========================

class FakeCapture:

    opened = 0
    released = 0
    frame_factory = staticmethod(textured_frame)

    def __init__(
        self,
        index
    ):

        FakeCapture.opened += 1
        self._open = True

    def isOpened(
        self
    ):

        return self._open

    def set(
        self,
        prop,
        value
    ):

        return True

    def read(
        self
    ):

        return True, FakeCapture.frame_factory()

    def release(
        self
    ):

        FakeCapture.released += 1
        self._open = False


class FakeClock:

    def __init__(
        self
    ):

        self.now = 1000.0

    def __call__(
        self
    ):

        return self.now


class LogCapture(logging.Handler):

    def __init__(
        self
    ):

        super().__init__()
        self.records = []

    def emit(
        self,
        record
    ):

        self.records.append(
            record
        )

    def messages(
        self,
        level
    ):

        return [
            r.getMessage()
            for r in self.records
            if r.levelno == level
        ]


def reset_fake(
    factory=textured_frame
):

    FakeCapture.opened = 0
    FakeCapture.released = 0
    FakeCapture.frame_factory = staticmethod(factory)


def reset_frame_store():

    frame_store.last_frame = None
    frame_store.last_frame_at = None
    frame_store.last_snapshot_path = None
    frame_store.last_snapshot_at = None
    frame_store.last_dark_snapshot_path = None
    frame_store.last_dark_snapshot_at = None


class FakeFaceDetector:

    def __init__(
        self,
        delay: float = 0.0
    ):

        self.delay = delay
        self.calls = 0
        self.threads = []

    def detect(
        self,
        frame,
        image_metrics=None
    ):

        self.calls += 1
        self.threads.append(
            threading.get_ident()
        )

        if self.delay:

            time.sleep(
                self.delay
            )

        return {
            "enabled": True,
            "detection_ready": True,
            "skipped": False,
            "skip_reason": None,
            "face_detected": False,
            "face_count": 0,
            "faces": [],
            "largest_face": None,
            "last_error": None,
        }


def make_camera(
    tmpdir: Path,
    black_frame_limit: int = 3,
    cooldown: float = 60.0
) -> CameraManager:

    camera = CameraManager()

    camera.snapshot_path = str(
        tmpdir / "latest.jpg"
    )

    camera.dark_snapshot_path = str(
        tmpdir / "latest_dark.jpg"
    )

    camera.black_frame_limit = black_frame_limit
    camera.black_frame_reopen_cooldown = cooldown
    camera.frame_flush_delay = 0
    camera.camera_open_retry_delay = 0
    camera.warmup_frames = 2

    camera._monotonic = FakeClock()

    return camera


class Patched:

    """Troca cv2.VideoCapture e o face_detector do camera_manager."""

    def __init__(
        self,
        detector=None
    ):

        self.detector = detector or FakeFaceDetector()

    def __enter__(
        self
    ):

        self._orig_capture = camera_module.cv2.VideoCapture
        self._orig_detector = camera_module.face_detector

        camera_module.cv2.VideoCapture = FakeCapture
        camera_module.face_detector = self.detector

        return self

    def __exit__(
        self,
        *exc
    ):

        camera_module.cv2.VideoCapture = self._orig_capture
        camera_module.face_detector = self._orig_detector

        return False


# =========================
# 1. LIMIAR DE BLUR
# =========================

def test_blur_threshold_default_and_config():

    assert DEFAULT_BLUR_THRESHOLD == 48.0

    original_get = config.get

    try:

        # Chave ausente -> default 48.
        def get_without_key(*keys, default=None):

            if keys == ("vision", "blur_threshold"):

                return default

            return original_get(*keys, default=default)

        config.get = get_without_key

        assert VisionAnalyzer().blur_threshold == 48.0

        # Chave configurada -> respeitada.
        def get_with_key(*keys, default=None):

            if keys == ("vision", "blur_threshold"):

                return 30

            return original_get(*keys, default=default)

        config.get = get_with_key

        assert VisionAnalyzer().blur_threshold == 30.0

        # Valor inválido -> default.
        def get_invalid(*keys, default=None):

            if keys == ("vision", "blur_threshold"):

                return "abc"

            return original_get(*keys, default=default)

        config.get = get_invalid

        assert VisionAnalyzer().blur_threshold == 48.0

    finally:

        config.get = original_get

    print("blur_threshold: default 48, configurável, inválido -> default: ok")


def test_blur_threshold_classification():

    # Frame sintético com nitidez na faixa medida na webcam real (66-79).
    gray, score = frame_with_blur_score_between(
        66,
        79
    )

    old = VisionAnalyzer(
        blur_threshold=80.0
    ).analyze(
        gray
    )

    new = VisionAnalyzer(
        blur_threshold=48.0
    ).analyze(
        gray
    )

    assert old["image_quality"] == "blurred", old
    assert old["face_ready"] is False

    assert new["image_quality"] == "ok", new
    assert new["face_ready"] is True

    # Desfoque de verdade continua sendo rejeitado com 48.
    really_blurred = cv2.GaussianBlur(
        gray,
        (0, 0),
        2.0
    )

    blurred = VisionAnalyzer(
        blur_threshold=48.0
    ).analyze(
        really_blurred
    )

    assert blurred["image_quality"] == "blurred", blurred

    print(
        f"classificação: score={score:.1f} -> blurred@80, ok@48; "
        f"desfocado score={blurred['blur_score']:.1f} -> blurred@48: ok"
    )


def test_face_detector_floor_follows_low_threshold():

    detector = face_module.face_detector

    metrics = {
        "image_quality": "ok",
        "brightness_mean": 120.0,
        "dark_ratio": 0.1,
        "blur_score": 40.0,
    }

    original_floor = detector.min_blur_score

    try:

        detector.min_blur_score = min(
            face_module.DETECTION_MIN_BLUR_SCORE,
            48.0
        )

        allowed, reason = detector._is_detection_allowed(
            metrics
        )

        assert not allowed and reason == "too_blurred_for_detection"

        detector.min_blur_score = min(
            face_module.DETECTION_MIN_BLUR_SCORE,
            35.0
        )

        allowed, reason = detector._is_detection_allowed(
            metrics
        )

        assert allowed, reason

    finally:

        detector.min_blur_score = original_floor

    print("piso do FaceDetector acompanha blur_threshold baixo: ok")


# =========================
# 2. VIGIA DE FRAMES PRETOS
# =========================

def test_black_frame_watchdog_reopens_with_backoff():

    reset_fake(
        black_frame
    )

    reset_frame_store()

    logs = LogCapture()

    logger.addHandler(
        logs
    )

    original_level = logger.level

    logger.setLevel(
        logging.DEBUG
    )

    try:

        with tempfile.TemporaryDirectory() as tmp, Patched():

            camera = make_camera(
                Path(tmp)
            )

            clock = camera._monotonic

            assert camera.start()
            assert FakeCapture.opened == 1

            # Frames 1 e 2: pretos, abaixo do limite -> sem reabrir.
            for _ in range(2):

                assert camera.capture_frame() is not None

                clock.now += 10

            assert FakeCapture.opened == 1
            assert camera.consecutive_black_frames == 2
            assert camera.camera_state != CAMERA_STATE_BLACK

            # Frame 3: atinge o limite -> WARNING + reabertura.
            camera.capture_frame()

            assert camera.camera_state == CAMERA_STATE_BLACK
            assert camera.camera_reopen_count == 1
            assert FakeCapture.opened == 2
            assert FakeCapture.released == 1
            assert camera.active is True

            warnings = logs.messages(
                logging.WARNING
            )

            assert any(
                "totalmente pretos" in m
                and "lente/obturador coberto" in m
                for m in warnings
            ), warnings

            # Continua preto dentro de 60 s: nada de reabrir em loop.
            for _ in range(5):

                clock.now += 10
                camera.capture_frame()

            assert FakeCapture.opened == 2, FakeCapture.opened
            assert camera.camera_reopen_count == 1

            # Passou o backoff (>= 60 s desde a reabertura): reabre de novo.
            clock.now += 10
            camera.capture_frame()

            assert camera.camera_reopen_count == 2
            assert FakeCapture.opened == 3

            # Um WARNING por sequência preta (no começo); as reaberturas
            # saem em DEBUG.
            def warnings_with(text):

                return [
                    m
                    for m in logs.messages(logging.WARNING)
                    if text in m
                ]

            assert len(warnings_with("totalmente pretos")) == 1
            assert len(warnings_with("reabrindo câmera")) == 0

            assert any(
                "reabrindo câmera" in m
                and "#2" in m
                for m in logs.messages(logging.DEBUG)
            ), logs.messages(logging.DEBUG)

            # Lente coberta por mais de 10 min: um INFO de resumo, sem
            # novos WARNINGs (sequência começou em t=1020).
            while clock.now < 1020 + 600 + 60:

                clock.now += 10
                camera.capture_frame()

            summaries = [
                m
                for m in logs.messages(logging.INFO)
                if "ainda preta" in m
            ]

            assert len(summaries) == 1, summaries
            assert "reaberturas" in summaries[0]
            assert len(warnings_with("reabrindo câmera")) == 0
            # Backoff exponencial: reaberturas em t=1020, 1080 (+60),
            # 1200 (+120), 1440 (+240); a próxima só em 1920 (+480).
            assert camera.camera_reopen_count == 4, camera.camera_reopen_count

            # Status exposto.
            status = camera.snapshot()

            assert status["camera_state"] == CAMERA_STATE_BLACK
            assert status["camera_reopen_count"] == 4
            assert status["camera_reopen_backoff"] == 480.0
            assert status["camera_available"] is True
            assert status["consecutive_black_frames"] >= 3

            # Normalizou: volta a ok com INFO, contador zerado.
            FakeCapture.frame_factory = staticmethod(textured_frame)

            opened_before = FakeCapture.opened

            clock.now += 10
            camera.capture_frame()

            assert camera.camera_state == CAMERA_STATE_OK
            assert camera.consecutive_black_frames == 0
            assert FakeCapture.opened == opened_before
            assert camera._reopen_delay == 60.0

            # Logs de rotina da reabertura (abrir/online) saíram em DEBUG.
            assert len([
                m
                for m in logs.messages(logging.INFO)
                if "Tentando abrir câmera" in m
            ]) == 1

            assert any(
                "voltou a entregar imagem" in m
                for m in logs.messages(logging.INFO)
            )

            # Nova sequência preta (backoff já vencido): volta a avisar em
            # WARNING. O backoff é global, não zera entre sequências.
            FakeCapture.frame_factory = staticmethod(black_frame)

            clock.now += 60

            for _ in range(3):

                clock.now += 10
                camera.capture_frame()

            assert len(warnings_with("totalmente pretos")) == 2
            assert len(warnings_with("reabrindo câmera")) == 0

            camera.stop()

    finally:

        logger.setLevel(
            original_level
        )

        logger.removeHandler(
            logs
        )

    print(
        "vigia de pretos: reabre no 3º, backoff de 60 s, 1 WARNING por "
        "sequência, resumo INFO após 10 min, volta a ok: ok"
    )


def dim_frame():

    # Quarto escuro de verdade: brilho baixo com ruído (não zeros).
    rng = np.random.default_rng(5)

    gray = rng.integers(2, 14, size=(480, 640), dtype=np.uint8)

    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


def test_black_relapse_keeps_sequence():

    """
    Pouca luz (2026-12-07): a reabertura traz a imagem escura por uns
    segundos e ela cai de novo. É a mesma sequência: 1 WARNING, backoff
    crescente até o teto, presença em escuro, 1 INFO no fim.
    """

    reset_fake(black_frame)
    reset_frame_store()

    logs = LogCapture()
    logger.addHandler(logs)
    original_level = logger.level
    logger.setLevel(logging.DEBUG)

    try:

        with tempfile.TemporaryDirectory() as tmp, Patched():

            camera = make_camera(Path(tmp))
            camera.black_frame_reopen_max_cooldown = 900.0
            camera.black_frame_relapse_seconds = 30.0
            clock = camera._monotonic

            assert camera.start()

            reopen_times = []
            states = set()

            for _ in range(500):

                before = camera.camera_reopen_count

                camera.capture_frame()

                if camera.camera_reopen_count != before:

                    reopen_times.append(clock.now)

                    # Depois de reabrir: 2 frames escuros e volta o preto.
                    for _ in range(2):

                        FakeCapture.frame_factory = staticmethod(dim_frame)
                        clock.now += 1
                        camera.capture_frame()
                        states.add(camera.camera_state)
                        assert camera.is_dark_state()

                    FakeCapture.frame_factory = staticmethod(black_frame)

                clock.now += 10

            intervals = [b - a for a, b in zip(reopen_times, reopen_times[1:])]

            # Backoff segue crescendo apesar das voltas escuras.
            assert intervals[:5] == [62, 122, 242, 482, 902], intervals

            warnings = [
                m for m in logs.messages(logging.WARNING)
                if "totalmente pretos" in m
            ]
            assert len(warnings) == 1, warnings
            assert not [
                m for m in logs.messages(logging.INFO)
                if "voltou a entregar" in m
            ]
            assert "dark" in states

            # Escuro de verdade que se mantém (sem recair) por 30 s:
            # a sequência acaba com 1 INFO e o backoff volta à base.
            FakeCapture.frame_factory = staticmethod(dim_frame)

            for _ in range(5):

                clock.now += 10
                camera.capture_frame()

            ends = [
                m for m in logs.messages(logging.INFO)
                if "voltou a entregar" in m
            ]
            assert len(ends) == 1 and "recaídas" in ends[0], ends
            assert camera._reopen_delay == 60.0
            assert camera.camera_state == "dark"

            # Luz boa logo depois da volta escura: encerra na hora.
            FakeCapture.frame_factory = staticmethod(black_frame)
            clock.now = camera._last_reopen_monotonic + 61

            for _ in range(3):
                clock.now += 1
                camera.capture_frame()

            FakeCapture.frame_factory = staticmethod(dim_frame)
            clock.now += 1
            camera.capture_frame()
            assert camera._black_recovered_at is not None

            FakeCapture.frame_factory = staticmethod(textured_frame)
            clock.now += 1
            camera.capture_frame()
            assert camera.camera_state == "ok"
            assert camera._black_recovered_at is None
            assert not camera.is_dark_state()

            camera.stop()

    finally:

        logger.setLevel(original_level)
        logger.removeHandler(logs)

    print(
        "pretos com recaída escura: mesma sequência, backoff até 900 s, "
        "1 WARNING e 1 INFO, presença em escuro: ok"
    )


def test_diagnostics_exposes_camera_state():

    from cosmo.data.diagnostics.diagnostics_manager import (
        diagnostics_manager
    )

    normalized = diagnostics_manager._normalize_vision_snapshot(
        {
            "camera_state": "black",
            "consecutive_black_frames": 7,
            "camera_reopen_count": 2,
        }
    )

    assert normalized["camera_state"] == "black"
    assert normalized["consecutive_black_frames"] == 7
    assert normalized["camera_reopen_count"] == 2

    empty = diagnostics_manager._normalize_vision_snapshot(
        {}
    )

    assert empty["camera_state"] == "unknown"
    assert empty["camera_reopen_count"] == 0

    print("diagnostics repassa camera_state/black frames/reaberturas: ok")


def test_black_reopen_exponential_backoff():

    reset_fake(
        black_frame
    )

    reset_frame_store()

    with tempfile.TemporaryDirectory() as tmp, Patched():

        camera = make_camera(
            Path(tmp),
            black_frame_limit=1,
            cooldown=60.0
        )

        camera.black_frame_reopen_max_cooldown = 900.0

        clock = camera._monotonic

        assert camera.start()

        reopen_times = []

        for _ in range(450):

            before = camera.camera_reopen_count

            camera.capture_frame()

            if camera.camera_reopen_count != before:

                reopen_times.append(
                    clock.now
                )

            clock.now += 10

        intervals = [
            b - a
            for a, b in zip(reopen_times, reopen_times[1:])
        ]

        assert intervals[:6] == [60, 120, 240, 480, 900, 900], intervals

        # Imagem normalizou: backoff volta ao valor base.
        FakeCapture.frame_factory = staticmethod(textured_frame)

        camera.capture_frame()

        assert camera._reopen_delay == 60.0

        FakeCapture.frame_factory = staticmethod(black_frame)

        clock.now = camera._last_reopen_monotonic + 60
        before = camera.camera_reopen_count

        camera.capture_frame()

        assert camera.camera_reopen_count == before + 1

        camera.stop()

    print(f"backoff exponencial: intervalos {intervals[:6]}, zera ao normalizar: ok")


def test_snapshot_does_not_touch_cv2_during_release():

    main_thread = threading.get_ident()
    touched_from_main = []

    class SlowCapture(FakeCapture):

        def isOpened(self):

            if threading.get_ident() == main_thread:

                touched_from_main.append(True)

            return super().isOpened()

        def release(self):

            time.sleep(0.001)

            super().release()

    reset_fake(
        textured_frame
    )

    reset_frame_store()

    with tempfile.TemporaryDirectory() as tmp, Patched():

        camera_module.cv2.VideoCapture = SlowCapture

        camera = make_camera(
            Path(tmp)
        )

        stop = threading.Event()
        errors = []

        def churn():

            try:

                while not stop.is_set():

                    camera.start()
                    camera.capture_frame()
                    camera.stop()

            except Exception as error:

                errors.append(error)

        worker = threading.Thread(
            target=churn
        )

        worker.start()

        seen = set()

        try:

            deadline = time.monotonic() + 1.0

            while time.monotonic() < deadline:

                status = camera.snapshot()

                seen.add(
                    status["camera_available"]
                )

                camera.is_available()

        finally:

            stop.set()
            worker.join()

    assert not errors, errors
    assert not touched_from_main, "snapshot()/is_available() tocou no cv2"
    assert seen <= {True, False}

    print(f"snapshot() concorrente com start/release em thread, sem cv2 no loop (viu {sorted(seen)}): ok")


def test_snapshot_write_is_atomic():

    import cosmo.vision.camera.frame_store as store_module

    reset_frame_store()

    frame_store.set_frame(
        textured_frame()
    )

    replaced = []
    original_replace = store_module.os.replace
    original_imwrite = store_module.cv2.imwrite

    def spy_replace(src, dst):

        replaced.append((str(src), str(dst)))

        return original_replace(src, dst)

    with tempfile.TemporaryDirectory() as tmp:

        target = Path(tmp) / "latest.jpg"

        store_module.os.replace = spy_replace

        try:

            assert frame_store.save_snapshot(str(target)) == str(target)

            assert len(replaced) == 1
            src, dst = replaced[0]
            assert dst == str(target)
            assert Path(src).parent == target.parent and src != dst

            good = target.read_bytes()

            # imwrite falhou: alvo intacto, nada de temporário sobrando.
            store_module.cv2.imwrite = lambda *a, **k: False

            assert frame_store.save_snapshot(str(target)) is None
            assert target.read_bytes() == good

            # Escuro também é atômico.
            store_module.cv2.imwrite = original_imwrite

            dark = Path(tmp) / "latest_dark.jpg"

            assert frame_store.save_snapshot(str(dark), dark=True) == str(dark)
            assert replaced[-1][1] == str(dark)

        finally:

            store_module.os.replace = original_replace
            store_module.cv2.imwrite = original_imwrite

        leftovers = sorted(
            p.name
            for p in Path(tmp).iterdir()
        )

        assert leftovers == ["latest.jpg", "latest_dark.jpg"], leftovers

    print("snapshot gravado via temporário + os.replace, sem sobras: ok")


async def test_disabled_vision_is_info_not_error():

    emitted = []

    async def fake_emit(event_name, data=None, priority=None):

        emitted.append(event_name)

    reset_fake()

    original_emit = vision_module.async_event_bus.emit
    original_camera = vision_module.vision_manager.camera_manager

    with tempfile.TemporaryDirectory() as tmp, Patched():

        camera = make_camera(
            Path(tmp)
        )

        camera.enabled = False

        vision_module.async_event_bus.emit = fake_emit
        vision_module.vision_manager.camera_manager = camera

        try:

            assert await vision_module.vision_manager.start() is False

        finally:

            vision_module.async_event_bus.emit = original_emit
            vision_module.vision_manager.camera_manager = original_camera

    assert vision_module.VISION_ERROR not in emitted, emitted
    assert FakeCapture.opened == 0

    print("vision.enabled=false: INFO, sem vision_error: ok")


def test_api_vision_status_survives_errors():

    from fastapi.testclient import TestClient

    from cosmo.interfaces.webui.webui_app import app

    client = TestClient(app)

    ok = client.get("/api/vision/status")

    assert ok.status_code == 200
    assert "camera_state" in ok.json()

    original = vision_module.vision_manager.snapshot

    def boom():

        raise AttributeError("'NoneType' object has no attribute 'isOpened'")

    vision_module.vision_manager.snapshot = boom

    try:

        broken = client.get("/api/vision/status")

    finally:

        vision_module.vision_manager.snapshot = original

    assert broken.status_code == 200
    assert broken.json()["camera_state"] == "error"
    assert "vision_status_error" in broken.json()["last_error"]

    print("/api/vision/status com exceção -> 200 + camera_state=error: ok")


def test_dark_but_not_black_is_dark_state():

    reset_fake(
        lambda: np.full(
            (480, 640, 3),
            2,
            dtype=np.uint8
        )
        + (np.indices((480, 640, 3)).sum(axis=0) % 3).astype(np.uint8)
    )

    reset_frame_store()

    with tempfile.TemporaryDirectory() as tmp, Patched():

        camera = make_camera(
            Path(tmp)
        )

        assert camera.start()

        for _ in range(5):

            camera.capture_frame()

        # Escuro com variação (não é lente coberta): sem reabrir.
        assert camera.image_quality == "unusable_dark", camera.image_quality
        assert camera.camera_state == CAMERA_STATE_DARK
        assert camera.camera_reopen_count == 0
        assert FakeCapture.opened == 1

        camera.stop()

    print("frame escuro com variação -> camera_state=dark, sem reabrir: ok")


# =========================
# 3. SNAPSHOT
# =========================

def test_dark_frame_does_not_overwrite_snapshot():

    reset_fake(
        textured_frame
    )

    reset_frame_store()

    with tempfile.TemporaryDirectory() as tmp, Patched():

        tmpdir = Path(tmp)

        camera = make_camera(
            tmpdir,
            black_frame_limit=3
        )

        assert camera.start()

        path = camera.save_snapshot()

        latest = tmpdir / "latest.jpg"
        latest_dark = tmpdir / "latest_dark.jpg"

        assert path == str(latest)
        assert latest.exists()

        good_bytes = latest.read_bytes()

        # Frames pretos (abaixo e acima do limite) não tocam latest.jpg.
        FakeCapture.frame_factory = staticmethod(black_frame)

        for _ in range(4):

            dark_path = camera.save_snapshot()

            assert dark_path == str(latest_dark), dark_path

        assert latest.read_bytes() == good_bytes
        assert latest_dark.exists()

        status = camera.snapshot()

        assert status["last_snapshot_path"] == str(latest)
        assert status["last_dark_snapshot_path"] == str(latest_dark)

        written = cv2.imread(
            str(latest),
            cv2.IMREAD_GRAYSCALE
        )

        assert written.mean() > 50, written.mean()

        # Voltou ao normal: latest.jpg atualizado de novo.
        FakeCapture.frame_factory = staticmethod(
            lambda: textured_frame(seed=99)
        )

        assert camera.save_snapshot() == str(latest)
        assert latest.read_bytes() != good_bytes

        camera.stop()

    print("snapshot: frame preto -> latest_dark.jpg, latest.jpg preservado: ok")


# =========================
# 4. FORA DO EVENT LOOP
# =========================

async def test_capture_and_detection_run_in_thread():

    reset_fake(
        textured_frame
    )

    reset_frame_store()

    detector = FakeFaceDetector(
        delay=0.4
    )

    emitted = []

    async def fake_emit(event_name, data=None, priority=None):

        emitted.append(
            (event_name, data)
        )

    original_emit = vision_module.async_event_bus.emit
    original_camera = vision_module.vision_manager.camera_manager

    with tempfile.TemporaryDirectory() as tmp, Patched(detector):

        camera = make_camera(
            Path(tmp)
        )

        vision_module.async_event_bus.emit = fake_emit
        vision_module.vision_manager.camera_manager = camera

        try:

            assert await vision_module.vision_manager.start()

            loop_thread = threading.get_ident()
            ticks = 0
            stop_ticker = asyncio.Event()

            async def ticker():

                nonlocal ticks

                while not stop_ticker.is_set():

                    ticks += 1

                    await asyncio.sleep(0.02)

            ticker_task = asyncio.create_task(
                ticker()
            )

            path = await vision_module.vision_manager.save_snapshot()

            stop_ticker.set()

            await ticker_task

            assert path == camera.snapshot_path
            assert detector.calls == 1
            assert detector.threads[0] != loop_thread

            # Detecção de 0,4 s em thread: o loop seguiu girando.
            assert ticks >= 10, ticks

            captured = [
                data
                for name, data in emitted
                if name == vision_module.VISION_FRAME_CAPTURED
            ]

            assert captured and captured[0]["dark"] is False
            assert captured[0]["camera_state"] == CAMERA_STATE_OK

            # Cancelamento gracioso: cancela no meio da detecção e o stop
            # espera a thread terminar antes de liberar a câmera.
            task = asyncio.create_task(
                vision_module.vision_manager.save_snapshot()
            )

            await asyncio.sleep(0.1)

            task.cancel()

            try:

                await task

            except asyncio.CancelledError:

                pass

            await vision_module.vision_manager.stop()

            assert camera.capture is None
            assert camera.active is False
            assert detector.calls == 2

        finally:

            vision_module.async_event_bus.emit = original_emit
            vision_module.vision_manager.camera_manager = original_camera

    print(
        f"captura+detecção em thread (loop girou {ticks}x), "
        f"cancelamento + stop seguros: ok"
    )


def test_face_detector_serializes_classifier():

    detector = face_module.face_detector

    active = 0
    max_active = 0
    guard = threading.Lock()

    def slow_detect(frame, image_metrics=None, **kwargs):

        nonlocal active, max_active

        with guard:

            active += 1
            max_active = max(max_active, active)

        time.sleep(0.05)

        with guard:

            active -= 1

        return {}

    original = detector._detect_locked

    detector._detect_locked = slow_detect

    try:

        threads = [
            threading.Thread(
                target=detector.detect,
                args=(None,)
            )
            for _ in range(4)
        ]

        for thread in threads:

            thread.start()

        for thread in threads:

            thread.join()

    finally:

        detector._detect_locked = original

    assert max_active == 1, max_active

    print("FaceDetector.detect serializado (sem uso concorrente do Haar): ok")


def test_log_line_separator():

    source = Path(
        camera_module.__file__
    ).read_text(
        encoding="utf-8"
    )

    assert "face_ready={analysis.get('face_ready', False)}, \"" in source
    # Independente da formatação (ruff format junta as linhas).
    assert re.search(r'logger\.debug\(\s*f"Frame fresco lido', source)

    print("log: separador face_ready/face_count e 'Frame fresco' em DEBUG: ok")


async def main():

    test_blur_threshold_default_and_config()
    test_blur_threshold_classification()
    test_face_detector_floor_follows_low_threshold()
    test_black_frame_watchdog_reopens_with_backoff()
    test_black_relapse_keeps_sequence()
    test_black_reopen_exponential_backoff()
    test_dark_but_not_black_is_dark_state()
    test_snapshot_does_not_touch_cv2_during_release()
    test_snapshot_write_is_atomic()
    await test_disabled_vision_is_info_not_error()
    test_api_vision_status_survives_errors()
    test_diagnostics_exposes_camera_state()
    test_dark_frame_does_not_overwrite_snapshot()
    await test_capture_and_detection_run_in_thread()
    test_face_detector_serializes_classifier()
    test_log_line_separator()

    print("test_vision_f08: OK")


if __name__ == "__main__":
    asyncio.run(main())
