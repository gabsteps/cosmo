"""
Lista de "coisas que quero saber" (F3.8).

Tabela curiosities (criada sob demanda, idempotente):
- key: identificador estável (catálogo ou quem adicionou);
- kind: pessoa | casa | palavra | visto;
- person_id: NULL = sobre a casa/todo mundo (F3.6 associa depois);
- status: open (pode perguntar) | learned (aprendeu) | dropped (desistiu)
  | disabled (saiu do YAML antes de ser perguntado) | retired (saiu
  para caber no teto de perguntas ativas);
- source: seed (curiosities.yaml) | llm (gerada pela chamada diária)
  | runtime (add_item de outro módulo);
- cooldown_until: epoch antes do qual não pergunta de novo;
- attempts / last_outcome: asked | ignored | declined | unclear | learned.
"""

import time

from cosmo.data.database.database import (
    db as default_db
)


STATUS_OPEN = "open"
STATUS_LEARNED = "learned"
STATUS_DROPPED = "dropped"
STATUS_DISABLED = "disabled"
STATUS_RETIRED = "retired"


class CuriosityRepository:

    def __init__(
        self,
        database=None
    ):

        self.db = database or default_db
        self._ready = False

    def ensure_table(self) -> None:

        if self._ready:
            return

        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS curiosities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL DEFAULT 'casa',
                question TEXT NOT NULL,
                person_id INTEGER,
                status TEXT NOT NULL DEFAULT 'open',
                attempts INTEGER NOT NULL DEFAULT 0,
                cooldown_until REAL NOT NULL DEFAULT 0,
                last_outcome TEXT,
                asked_at REAL,
                answered_at REAL,
                memory_id INTEGER,
                source TEXT NOT NULL DEFAULT 'seed',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS system_state (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )

        self._ready = True

    def add(
        self,
        key: str,
        kind: str,
        question: str,
        person_id: int | None = None,
        source: str = "seed"
    ) -> bool:

        """True se entrou (chave nova). Item existente não muda."""

        self.ensure_table()

        cursor = self.db.execute(
            """
            INSERT OR IGNORE INTO curiosities(key, kind, question,
                                              person_id, source)
            VALUES(?, ?, ?, ?, ?)
            """,
            (key, kind, question, person_id, source)
        )

        return cursor.rowcount > 0

    def refresh_unasked(
        self,
        key: str,
        kind: str,
        question: str
    ) -> bool:

        """
        Item do catálogo nunca perguntado: acompanha o texto do YAML (e
        volta a valer se tinha sido desativado). True se mudou algo.
        """

        self.ensure_table()

        cursor = self.db.execute(
            """
            UPDATE curiosities
            SET kind = ?, question = ?, status = 'open'
            WHERE key = ? AND source = 'seed' AND attempts = 0
            AND status IN ('open', 'disabled')
            AND (kind != ? OR question != ? OR status != 'open')
            """,
            (kind, question, key, kind, question)
        )

        return cursor.rowcount > 0

    def disable_unasked_except(
        self,
        keys
    ) -> int:

        """Itens do catálogo nunca perguntados fora de `keys`: disabled."""

        self.ensure_table()

        keys = list(keys)

        cursor = self.db.execute(
            f"""
            UPDATE curiosities SET status = 'disabled'
            WHERE source = 'seed' AND attempts = 0 AND status = 'open'
            {f"AND key NOT IN ({','.join('?' for _ in keys)})" if keys else ""}
            """,
            tuple(keys)
        )

        return cursor.rowcount

    def all_questions(self) -> list:

        self.ensure_table()

        return self.db.fetchall(
            "SELECT id, key, kind, question, status FROM curiosities"
        )

    def retire_excess(
        self,
        max_active: int
    ) -> int:

        """
        Mais de max_active perguntas abertas: aposenta as mais tentadas
        e, entre elas, as mais velhas. Devolve quantas saíram.
        """

        self.ensure_table()

        rows = self.db.fetchall(
            """
            SELECT id FROM curiosities WHERE status = 'open'
            ORDER BY attempts DESC, id ASC
            """
        )

        excess = len(rows) - int(max_active)

        if excess <= 0:
            return 0

        ids = [row["id"] for row in rows[:excess]]

        self.db.execute(
            f"""
            UPDATE curiosities SET status = 'retired'
            WHERE id IN ({','.join('?' for _ in ids)})
            """,
            tuple(ids)
        )

        return len(ids)

    def get(self, item_id: int):

        self.ensure_table()

        return self.db.fetchone(
            "SELECT * FROM curiosities WHERE id = ?",
            (item_id,)
        )

    def askable(
        self,
        now: float | None = None,
        person_id: int | None = None
    ) -> list:

        """Abertas e fora do cooldown, menos tentativas primeiro."""

        self.ensure_table()

        now = time.time() if now is None else now

        return self.db.fetchall(
            """
            SELECT * FROM curiosities
            WHERE status = 'open'
            AND cooldown_until <= ?
            AND (person_id IS NULL OR person_id = ?)
            ORDER BY attempts ASC, id ASC
            """,
            (now, person_id)
        )

    def update(
        self,
        item_id: int,
        **fields
    ) -> None:

        self.ensure_table()

        allowed = {
            "status", "attempts", "cooldown_until", "last_outcome",
            "asked_at", "answered_at", "memory_id", "question",
        }

        fields = {
            key: value
            for key, value in fields.items()
            if key in allowed
        }

        if not fields:
            return

        self.db.execute(
            f"""
            UPDATE curiosities
            SET {', '.join(f'{key} = ?' for key in fields)}
            WHERE id = ?
            """,
            (*fields.values(), item_id)
        )

    def counts(self) -> dict:

        self.ensure_table()

        return {
            row["status"]: row["total"]
            for row in self.db.fetchall(
                """
                SELECT status, COUNT(*) AS total
                FROM curiosities GROUP BY status
                """
            )
        }

    def get_state(self, key: str, default=None):

        self.ensure_table()

        row = self.db.fetchone(
            "SELECT value FROM system_state WHERE key = ?",
            (key,)
        )

        return default if row is None else row["value"]

    def set_state(self, key: str, value) -> None:

        self.ensure_table()

        self.db.execute(
            """
            INSERT INTO system_state(key, value) VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value))
        )


curiosity_repository = CuriosityRepository()
