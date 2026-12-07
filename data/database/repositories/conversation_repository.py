from cosmo.data.database.database import (
    db
)


class ConversationRepository:

    def add_message(self, user_id, role, message):
        db.execute(
            """
            INSERT INTO conversations(user_id, role, message)
            VALUES(?, ?, ?)
            """,
            (user_id, role, message)
        )

    def get_conversation_history(self, user_id, limit=20):
        return db.fetchall(
            """
            SELECT * FROM conversations
            WHERE user_id = ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (user_id, limit)
        )

    def clear_history(self, user_id):
        db.execute(
            """
            DELETE FROM conversations
            WHERE user_id = ?
            """,
            (user_id,)
        )
        
    def get_recent_conversation_context(
        self,
        user_id,
        limit=20
    ):

        return db.fetchall(
            """
            SELECT *
            FROM (
                SELECT *
                FROM conversations
                WHERE user_id = ?
                ORDER BY timestamp DESC
                LIMIT ?
            )
            ORDER BY timestamp DESC
            """,
            (
                user_id,
                limit
            )
        )

    def get_user_messages_since(
        self,
        hours=24,
        limit=30
    ):

        """Falas da pessoa nas últimas `hours` horas (mais novas primeiro)."""

        return db.fetchall(
            """
            SELECT message, timestamp
            FROM conversations
            WHERE role = 'user'
            AND timestamp >= datetime('now', ?)
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (
                f"-{int(hours)} hours",
                limit
            )
        )


conversation_repository = ConversationRepository()