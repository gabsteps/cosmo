from cosmo.data.database.database import (
    db
)

import json
import sqlite3


class EventRepository:

    def emit_event(
        self,
        event_type,
        payload=None
    ):

        db.execute(
            """
            INSERT INTO events(type, payload)
            VALUES(?, ?)
            """,
            (
                event_type,
                json.dumps(
                    payload,
                    ensure_ascii=False,
                    default=str
                )
                if payload
                else None
            )
        )

    def get_recent_events(
        self,
        limit=50,
        event_type=None
    ):

        if event_type:

            return db.fetchall(
                """
                SELECT *
                FROM events
                WHERE type = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (
                    event_type,
                    limit
                )
            )

        return db.fetchall(
            """
            SELECT *
            FROM events
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (
                limit,
            )
        )

    def delete_older_than(
        self,
        days: int,
        batch_size: int = 5000
    ) -> int:

        """
        Remove eventos com created_at mais antigo que `days` dias.

        Usa conexão própria (não o lock compartilhado de `db`)
        e apaga em lotes curtos, para não travar as gravações
        de eventos feitas pelo event loop. Retorna o total removido.
        """

        cutoff = f"-{int(days)} days"

        query = """
            DELETE FROM events
            WHERE id IN (
                SELECT id
                FROM events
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


event_repository = EventRepository()