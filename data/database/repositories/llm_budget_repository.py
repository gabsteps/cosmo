from datetime import datetime, timezone

from cosmo.data.database.database import (
    db as default_db
)


class LLMBudgetRepository:

    """
    Contador diário de chamadas/tokens de LLM por
    provider/modelo/finalidade. A tabela é criada sob demanda.
    """

    def __init__(
        self,
        database=None
    ):

        self.db = database or default_db
        self._ready = False

    def ensure_table(self):

        if self._ready:
            return

        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS llm_budget(
                day TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT '',
                purpose TEXT NOT NULL DEFAULT 'chat',
                requests INTEGER NOT NULL DEFAULT 0,
                tokens INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(day, provider, model, purpose)
            )
            """
        )

        self._ready = True

    def increment(
        self,
        day,
        provider,
        model,
        purpose,
        requests=1,
        tokens=0
    ):

        self.ensure_table()

        self.db.execute(
            """
            INSERT INTO llm_budget(
                day, provider, model, purpose,
                requests, tokens, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(day, provider, model, purpose)
            DO UPDATE SET
                requests = requests + excluded.requests,
                tokens = tokens + excluded.tokens,
                updated_at = excluded.updated_at
            """,
            (
                day,
                provider,
                model or "",
                purpose or "chat",
                int(requests),
                int(tokens or 0),
                datetime.now(timezone.utc).isoformat()
            )
        )

    def get_day(
        self,
        day,
        provider
    ):

        self.ensure_table()

        return self.db.fetchall(
            """
            SELECT model, purpose, requests, tokens
            FROM llm_budget
            WHERE day = ? AND provider = ?
            """,
            (
                day,
                provider
            )
        )

    def delete_before(
        self,
        day
    ):

        self.ensure_table()

        self.db.execute(
            """
            DELETE FROM llm_budget
            WHERE day < ?
            """,
            (day,)
        )


llm_budget_repository = LLMBudgetRepository()
