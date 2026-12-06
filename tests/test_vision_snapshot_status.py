"""
Situação da imagem servida pela WebUI (latest.jpg): o status diz quando ela
foi gravada e se é atual (live) ou velha (black/dark/error/stale/none), e o
painel mostra o aviso em vez de exibir um quadro velho como se fosse atual.

Não abre a câmera real: só mexe no estado do camera_manager e num
latest.jpg temporário.

Rodar a partir do diretório pai do pacote:
    python -m cosmo.tests.test_vision_snapshot_status
"""

import os
import tempfile
import time
from pathlib import Path

import numpy as np
import cv2

from fastapi.testclient import TestClient

from cosmo.interfaces.webui.webui_app import app, STATIC_DIR
from cosmo.vision.camera import camera_manager as camera_module
from cosmo.vision.camera.camera_manager import camera_manager
from cosmo.vision.camera.frame_store import frame_store


class CameraStateGuard:

    """Salva e restaura o estado do camera_manager e do frame_store."""

    FIELDS = (
        "snapshot_path",
        "camera_state",
        "_available",
        "enabled",
        "snapshot_stale_seconds",
    )

    def __enter__(self):

        self.saved = {
            name: getattr(camera_manager, name)
            for name in self.FIELDS
        }
        self.saved_store = frame_store.last_snapshot_path
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "latest.jpg"

        camera_manager.snapshot_path = str(self.path)
        camera_manager.enabled = True
        camera_manager._available = True
        camera_manager.camera_state = camera_module.CAMERA_STATE_OK
        camera_manager.snapshot_stale_seconds = 30.0
        frame_store.last_snapshot_path = None

        return self

    def write(self, age_seconds: float = 0.0):

        cv2.imwrite(
            str(self.path),
            np.full((48, 64), 120, dtype=np.uint8)
        )

        mtime = time.time() - age_seconds

        os.utime(self.path, (mtime, mtime))

    def __exit__(self, *exc):

        for name, value in self.saved.items():
            setattr(camera_manager, name, value)

        frame_store.last_snapshot_path = self.saved_store
        self.tmp.cleanup()


def test_status_by_state_and_age():

    with CameraStateGuard() as guard:

        info = camera_manager.served_snapshot_info()
        assert info == {"file_at": None, "age_seconds": None, "status": "none"}, info

        guard.write(age_seconds=1)
        info = camera_manager.served_snapshot_info()
        assert info["status"] == "live", info
        assert info["file_at"] and info["age_seconds"] < 5, info

        # Câmera entregando pretos: a imagem é a última boa, mesmo recente.
        camera_manager.camera_state = camera_module.CAMERA_STATE_BLACK
        assert camera_manager.served_snapshot_info()["status"] == "black"

        camera_manager.camera_state = camera_module.CAMERA_STATE_ERROR
        assert camera_manager.served_snapshot_info()["status"] == "error"

        # Câmera fechada (indisponível) também é imagem velha.
        camera_manager.camera_state = camera_module.CAMERA_STATE_OK
        camera_manager._available = False
        assert camera_manager.served_snapshot_info()["status"] == "error"
        camera_manager._available = True

        guard.write(age_seconds=120)
        info = camera_manager.served_snapshot_info()
        assert info["status"] == "stale", info
        assert 110 < info["age_seconds"] < 130, info

        camera_manager.camera_state = camera_module.CAMERA_STATE_DARK
        assert camera_manager.served_snapshot_info()["status"] == "dark"

        # Escuro mas imagem recente (quality "dark" ainda grava latest.jpg).
        guard.write(age_seconds=1)
        assert camera_manager.served_snapshot_info()["status"] == "live"

        snapshot = camera_manager.snapshot()

        for key in ("snapshot_file_at", "snapshot_age_seconds", "snapshot_status"):
            assert key in snapshot, key

    print("snapshot_status por estado e idade: ok")


def test_snapshot_endpoint_headers():

    client = TestClient(app)

    with CameraStateGuard() as guard:

        guard.write(age_seconds=300)
        camera_manager.camera_state = camera_module.CAMERA_STATE_BLACK

        response = client.get("/api/vision/snapshot")

        assert response.status_code == 200, response.status_code
        assert response.headers["x-snapshot-status"] == "black", response.headers
        assert response.headers["x-snapshot-at"], response.headers
        assert response.headers["cache-control"] == "no-store", response.headers

        status = client.get("/api/vision/status").json()

        assert status["snapshot_status"] == "black", status.get("snapshot_status")
        assert status["snapshot_age_seconds"] >= 290, status.get("snapshot_age_seconds")

        # O painel lê o status compacto (o mesmo do /api/status/stream).
        compact = client.get("/api/status/compact").json()["vision"]

        assert compact["snapshot_status"] == "black", compact.get("snapshot_status")
        assert compact["snapshot_file_at"] == status["snapshot_file_at"], compact

    print("/api/vision/snapshot com cabeçalhos de idade/situação: ok")


def test_pages_show_the_warning():

    client = TestClient(app)

    vision_html = client.get("/vision").text

    assert 'id="vision-stale-banner"' in vision_html
    assert 'id="vision-snapshot-at"' in vision_html

    dashboard_html = client.get("/").text

    assert 'id="vision-snapshot-note"' in dashboard_html

    common = Path(STATIC_DIR / "js" / "common.js").read_text(encoding="utf-8")
    vision_js = Path(STATIC_DIR / "js" / "vision.js").read_text(encoding="utf-8")
    dashboard_js = Path(STATIC_DIR / "js" / "dashboard.js").read_text(encoding="utf-8")

    assert "function describeVisionSnapshot" in common

    for status in ("live", "black", "error", "dark", "stale", "none"):
        assert f'case "{status}"' in common, status

    assert "describeVisionSnapshot" in vision_js
    assert "describeVisionSnapshot" in dashboard_js

    print("painel e página de visão com o aviso de imagem velha: ok")


def main():

    test_status_by_state_and_age()
    test_snapshot_endpoint_headers()
    test_pages_show_the_warning()

    print("test_vision_snapshot_status: OK")


if __name__ == "__main__":
    main()
