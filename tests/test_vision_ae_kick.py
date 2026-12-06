"""
Frames pretos que vêm da própria webcam (exposição automática travada):
a cada reabertura por frames pretos o CameraManager alterna auto_exposure
manual -> automático com a câmera transmitindo, e sempre devolve o
automático. Não mexe se a exposição estava em manual nem se a opção estiver
desligada.

Não abre a câmera real (câmera falsa do test_vision_f08).

Rodar a partir do diretório pai do pacote:
    python -m cosmo.tests.test_vision_ae_kick
"""

import tempfile
from pathlib import Path

import cv2

import cosmo.vision.camera.camera_manager as camera_module

from cosmo.tests.test_vision_f08 import (
    FakeCapture,
    Patched,
    black_frame,
    make_camera,
    reset_fake,
    reset_frame_store,
)


class AeCapture(FakeCapture):

    """Câmera falsa com o controle auto_exposure (valores V4L2)."""

    initial_ae = 3
    calls = []

    def __init__(self, index):

        super().__init__(index)
        self.ae = AeCapture.initial_ae

    def get(self, prop):

        if prop == cv2.CAP_PROP_AUTO_EXPOSURE:
            return float(self.ae)

        return 0.0

    def set(self, prop, value):

        if prop == cv2.CAP_PROP_AUTO_EXPOSURE:
            self.ae = value
            AeCapture.calls.append(value)

        return True


class PatchedAe(Patched):

    def __enter__(self):

        super().__enter__()
        camera_module.cv2.VideoCapture = AeCapture

        return self


def run_black_sequence(initial_ae: int = 3, enabled: bool = True):

    reset_fake(black_frame)
    reset_frame_store()

    AeCapture.initial_ae = initial_ae
    AeCapture.calls = []

    with tempfile.TemporaryDirectory() as tmp, PatchedAe():

        camera = make_camera(Path(tmp))
        camera.black_frame_ae_kick = enabled

        assert camera.start()

        # 3 pretos seguidos -> reabertura (+ alternância de exposição).
        for _ in range(3):
            camera.capture_frame()

        assert camera.camera_reopen_count == 1, camera.camera_reopen_count
        assert camera.camera_state == camera_module.CAMERA_STATE_BLACK

        final_ae = camera.capture.ae
        kicks = camera.ae_kick_count
        snapshot = camera.snapshot()

        camera.stop()

    return AeCapture.calls, final_ae, kicks, snapshot


def test_reopen_kicks_auto_exposure():

    calls, final_ae, kicks, snapshot = run_black_sequence()

    assert calls == [1, 3], calls
    assert final_ae == 3, final_ae
    assert kicks == 1 and snapshot["ae_kick_count"] == 1, kicks

    print("reabertura por pretos alterna auto_exposure 1 -> 3: ok")


def test_manual_exposure_is_left_alone():

    calls, final_ae, kicks, _ = run_black_sequence(initial_ae=1)

    assert calls == [], calls
    assert final_ae == 1, final_ae
    assert kicks == 0, kicks

    print("exposição manual não é tocada: ok")


def test_kick_can_be_disabled():

    calls, _, kicks, _ = run_black_sequence(enabled=False)

    assert calls == [] and kicks == 0, calls

    print("vision.black_frame_ae_kick=false desliga: ok")


def test_capture_without_get_is_safe():

    # A câmera falsa antiga não tem get(): não pode quebrar a reabertura.
    reset_fake(black_frame)
    reset_frame_store()

    with tempfile.TemporaryDirectory() as tmp, Patched():

        camera = make_camera(Path(tmp))

        assert camera.start()

        for _ in range(3):
            camera.capture_frame()

        assert camera.camera_reopen_count == 1
        assert camera.active is True
        assert camera.ae_kick_count == 0

        camera.stop()

    print("câmera sem get() continua reabrindo: ok")


def main():

    test_reopen_kicks_auto_exposure()
    test_manual_exposure_is_left_alone()
    test_kick_can_be_disabled()
    test_capture_without_get_is_safe()

    print("test_vision_ae_kick: OK")


if __name__ == "__main__":
    main()
