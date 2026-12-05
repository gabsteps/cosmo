from pathlib import Path
from datetime import datetime, timezone
import os
import tempfile

import cv2


class FrameStore:

    def __init__(
        self
    ):

        self.last_frame = None
        self.last_frame_at = None
        self.last_snapshot_path = None
        self.last_snapshot_at = None
        self.last_dark_snapshot_path = None
        self.last_dark_snapshot_at = None

    def set_frame(
        self,
        frame
    ) -> None:

        self.last_frame = frame
        self.last_frame_at = datetime.now(
            timezone.utc
        ).isoformat()

    def get_frame(
        self
    ):

        return self.last_frame

    def save_snapshot(
        self,
        path: str,
        dark: bool = False
    ) -> str | None:

        """
        Grava o último frame em `path`.

        Com dark=True o arquivo é gravado como frame escuro/preto: não
        altera last_snapshot_path, que continua apontando para o último
        frame útil (o servido pela WebUI).
        """

        if self.last_frame is None:
            return None

        snapshot_path = Path(
            path
        )

        snapshot_path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        if not self._write_atomic(
            snapshot_path,
            self.last_frame
        ):
            return None

        saved_at = datetime.now(
            timezone.utc
        ).isoformat()

        if dark:

            self.last_dark_snapshot_path = str(
                snapshot_path
            )

            self.last_dark_snapshot_at = saved_at

            return self.last_dark_snapshot_path

        self.last_snapshot_path = str(
            snapshot_path
        )

        self.last_snapshot_at = saved_at

        return self.last_snapshot_path

    @staticmethod
    def _write_atomic(
        path: Path,
        frame
    ) -> bool:

        """
        Grava num temporário do mesmo diretório e troca com os.replace:
        quem lê (WebUI) nunca vê um JPEG pela metade.
        """

        suffix = path.suffix or ".jpg"

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.stem}.",
            suffix=suffix,
            dir=str(path.parent)
        )

        os.close(
            fd
        )

        try:

            if not cv2.imwrite(
                tmp_name,
                frame
            ):
                return False

            os.replace(
                tmp_name,
                path
            )

            tmp_name = None

            return True

        finally:

            if tmp_name is not None:

                try:

                    os.unlink(
                        tmp_name
                    )

                except FileNotFoundError:

                    pass

    def snapshot(
        self
    ) -> dict:

        return {
            "last_frame_at": self.last_frame_at,
            "last_snapshot_path": self.last_snapshot_path,
            "last_snapshot_at": self.last_snapshot_at,
            "last_dark_snapshot_path": self.last_dark_snapshot_path,
            "last_dark_snapshot_at": self.last_dark_snapshot_at,
            "has_frame": self.last_frame is not None,
        }


frame_store = FrameStore()
