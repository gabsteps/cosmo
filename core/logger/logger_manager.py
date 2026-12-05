import atexit
import logging
import logging.handlers
import queue
from pathlib import Path

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.core.logger.sqlite_log_handler import (
    SQLiteLogHandler,
    SQLiteQueueHandler
)


DEFAULT_FILE_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_FILE_BACKUP_COUNT = 3


class LoggerManager:

    def __init__(self):

        self.logger = logging.getLogger(
            "cosmo"
        )

        self.sqlite_queue_handler = None
        self.sqlite_listener = None

        self.logger.propagate = False

        if not self.logger.handlers:
            self._setup_handlers()

        else:
            self.logger.setLevel(
                self._get_level()
            )

    def _resolve_level(
        self,
        key: str,
        default: str
    ):

        level_name = (
            config.get(
                "logs",
                key
            )
            or default
        )

        return getattr(
            logging,
            str(level_name).upper(),
            getattr(
                logging,
                default
            )
        )

    def _get_level(
        self
    ):

        return self._resolve_level(
            "level",
            "INFO"
        )

    def _get_sqlite_level(
        self
    ):

        return self._resolve_level(
            "sqlite_level",
            "WARNING"
        )

    def _setup_handlers(
        self
    ):

        level = self._get_level()

        formatter = logging.Formatter(
            "[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s"
        )

        console_handler = logging.StreamHandler()
        console_handler.setLevel(
            level
        )
        console_handler.setFormatter(
            formatter
        )

        self.logger.addHandler(
            console_handler
        )

        log_path = config.get(
            "logs",
            "path"
        )

        if log_path:

            file_path = Path(
                log_path
            )

            file_path.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            file_handler = logging.handlers.RotatingFileHandler(
                file_path,
                maxBytes=int(
                    config.get(
                        "logs",
                        "file_max_bytes"
                    )
                    or DEFAULT_FILE_MAX_BYTES
                ),
                backupCount=int(
                    config.get(
                        "logs",
                        "file_backup_count"
                    )
                    or DEFAULT_FILE_BACKUP_COUNT
                ),
                encoding="utf-8"
            )

            file_handler.setLevel(
                level
            )

            file_handler.setFormatter(
                formatter
            )

            self.logger.addHandler(
                file_handler
            )

        logger_level = level

        sqlite_enabled = config.get(
            "logs",
            "sqlite_enabled"
        )

        if sqlite_enabled is not False:

            sqlite_level = self._get_sqlite_level()

            logger_level = min(
                level,
                sqlite_level
            )

            # O SQLite grava numa thread de fundo (QueueListener),
            # fora do event loop. O loop só faz put_nowait na fila.
            log_queue = queue.SimpleQueue()

            self.sqlite_queue_handler = SQLiteQueueHandler(
                log_queue
            )
            self.sqlite_queue_handler.setLevel(
                sqlite_level
            )

            sqlite_handler = SQLiteLogHandler()

            self.sqlite_listener = logging.handlers.QueueListener(
                log_queue,
                sqlite_handler,
                respect_handler_level=False
            )

            self.sqlite_listener.start()

            self.logger.addHandler(
                self.sqlite_queue_handler
            )

            atexit.register(
                self.shutdown
            )

        self.logger.setLevel(
            logger_level
        )

    def shutdown(
        self
    ) -> None:

        """
        Para o QueueListener do SQLite, gravando o que
        ainda estiver na fila. Pode ser chamado mais de uma vez.
        """

        listener = self.sqlite_listener
        queue_handler = self.sqlite_queue_handler

        self.sqlite_listener = None
        self.sqlite_queue_handler = None

        if queue_handler is not None:

            self.logger.removeHandler(
                queue_handler
            )

        if listener is None:
            return

        # stop() enfileira o sentinela e aguarda a thread
        # processar todos os registros pendentes.
        listener.stop()

        for handler in listener.handlers:

            try:
                handler.close()

            except Exception:
                pass

        if queue_handler is not None:
            queue_handler.close()


logger_manager = LoggerManager()

logger = logger_manager.logger


def shutdown_logging() -> None:

    logger_manager.shutdown()
