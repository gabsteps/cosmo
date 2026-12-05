import os
import sqlite3
from pathlib import Path

from cosmo.core.config.settings_manager import (
    config
)

from cosmo.data.database.database import (
    db
)


class LogRepository:

    def __init__(
        self
    ):

        self.repository_file = Path(
            __file__
        ).resolve()

        self.cosmo_root = self.repository_file.parents[3]
        self.project_root = self.repository_file.parents[4]

        self.database_path = self._resolve_database_path()

    def _resolve_database_path(
        self
    ) -> Path:

        # Mesmo banco do Database (COSMO_DB_PATH em testes).
        if os.environ.get("COSMO_DB_PATH"):
            return Path(db.path)

        configured_path = (
            config.get(
                "database",
                "path"
            )
            or config.get(
                "database",
                "database_path"
            )
            or config.get(
                "database",
                "sqlite_path"
            )
            or "cosmo/data/database/cosmo.db"
        )

        path = Path(
            configured_path
        )

        if path.is_absolute():
            return path

        candidates = [
            self.project_root / path,
            self.cosmo_root / path,
            self.project_root / "cosmo" / path,
            self.cosmo_root / "data/database/cosmo.db",
            self.project_root / "cosmo/data/database/cosmo.db",
        ]

        for candidate in candidates:

            if candidate.exists():
                return candidate

        return candidates[-1]

    def _connect(
        self
    ):

        if not self.database_path.exists():

            raise FileNotFoundError(
                f"Banco de dados não encontrado: {self.database_path}"
            )

        connection = sqlite3.connect(
            str(
                self.database_path
            )
        )

        connection.row_factory = sqlite3.Row

        return connection

    def open_connection(
        self,
        check_same_thread: bool = True
    ):

        """
        Conexão dedicada, fora do fluxo do event loop:
        gravação de logs na thread do QueueListener
        e limpeza na thread de manutenção.
        """

        if not self.database_path.exists():

            raise FileNotFoundError(
                f"Banco de dados não encontrado: {self.database_path}"
            )

        connection = sqlite3.connect(
            str(
                self.database_path
            ),
            timeout=10,
            check_same_thread=check_same_thread
        )

        connection.execute(
            "PRAGMA synchronous = NORMAL;"
        )

        return connection

    def add_log(
        self,
        level: str,
        message: str,
        logger: str | None = None,
        logger_name: str | None = None,
        module: str | None = None,
        function: str | None = None,
        line: int | None = None,
        exception: str | None = None,
        created_at: str | None = None,
    ) -> None:

        connection = self._connect()

        try:

            self.insert_log(
                connection=connection,
                level=level,
                message=message,
                logger=logger,
                logger_name=logger_name,
                module=module,
                function=function,
                line=line,
                exception=exception,
                created_at=created_at,
            )

        finally:

            connection.close()

    def insert_log(
        self,
        connection,
        level: str,
        message: str,
        logger: str | None = None,
        logger_name: str | None = None,
        module: str | None = None,
        function: str | None = None,
        line: int | None = None,
        exception: str | None = None,
        created_at: str | None = None,
    ) -> None:

        resolved_logger = (
            logger
            or logger_name
            or "cosmo"
        )

        query = """
            INSERT INTO logs (
                level,
                logger,
                message,
                module,
                function,
                line,
                exception,
                created_at
            )
            VALUES (
                ?,
                ?,
                ?,
                ?,
                ?,
                ?,
                ?,
                COALESCE(?, datetime('now'))
            )
        """

        params = (
            level,
            resolved_logger,
            message,
            module,
            function,
            line,
            exception,
            created_at,
        )

        connection.execute(
            query,
            params
        )

        connection.commit()

    def delete_older_than(
        self,
        days: int,
        batch_size: int = 5000
    ) -> int:

        """
        Remove logs com created_at mais antigo que `days` dias.

        Apaga em lotes curtos para não segurar o lock de escrita
        do SQLite por muito tempo. Retorna o total removido.

        Usa db.path (o mesmo arquivo que a manutenção compacta).
        """

        cutoff = f"-{int(days)} days"

        query = """
            DELETE FROM logs
            WHERE id IN (
                SELECT id
                FROM logs
                WHERE created_at < datetime('now', ?)
                LIMIT ?
            )
        """

        total_deleted = 0

        connection = sqlite3.connect(
            str(
                db.path
            ),
            timeout=10
        )

        try:

            while True:

                cursor = connection.execute(
                    query,
                    (
                        cutoff,
                        batch_size,
                    )
                )

                connection.commit()

                deleted = cursor.rowcount or 0

                total_deleted += deleted

                if deleted < batch_size:
                    break

        finally:

            connection.close()

        return total_deleted

    def get_recent_logs(
        self,
        limit: int = 200,
        level: str | None = None,
        search: str | None = None,
        logger_name: str | None = None,
        module: str | None = None,
        function: str | None = None,
    ):

        query = """
            SELECT
                id,
                level,
                logger,
                message,
                module,
                function,
                line,
                exception,
                created_at
            FROM logs
            WHERE 1 = 1
        """

        params = []

        if level:

            query += """
                AND level = ?
            """

            params.append(
                level
            )

        if logger_name:

            query += """
                AND logger LIKE ?
            """

            params.append(
                f"%{logger_name}%"
            )

        if module:

            query += """
                AND module LIKE ?
            """

            params.append(
                f"%{module}%"
            )

        if function:

            query += """
                AND function LIKE ?
            """

            params.append(
                f"%{function}%"
            )

        if search:

            query += """
                AND (
                    level LIKE ?
                    OR logger LIKE ?
                    OR message LIKE ?
                    OR module LIKE ?
                    OR function LIKE ?
                    OR CAST(line AS TEXT) LIKE ?
                    OR exception LIKE ?
                    OR created_at LIKE ?
                )
            """

            search_value = f"%{search}%"

            params.extend(
                [
                    search_value,
                    search_value,
                    search_value,
                    search_value,
                    search_value,
                    search_value,
                    search_value,
                    search_value,
                ]
            )

        query += """
            ORDER BY id DESC
            LIMIT ?
        """

        params.append(
            limit
        )

        connection = self._connect()

        try:

            cursor = connection.execute(
                query,
                tuple(
                    params
                )
            )

            return cursor.fetchall()

        finally:

            connection.close()


log_repository = LogRepository()