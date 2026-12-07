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

Por pessoa (F4 R2): pergunta do tipo "pessoa" sem person_id é um modelo
que vale para cada pessoa reconhecida; o andamento com cada uma fica em
curiosity_person (mesmos campos). A mesma pergunta pode ir a pessoas
diferentes, nunca de novo à mesma depois de aprendida. Pergunta com
person_id é só daquela pessoa. Na migração, as já aprendidas com dono
passam para curiosity_person; as aprendidas sem dono (antes da F4) não
são reperguntadas.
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

        created = self.db.fetchone(
            "SELECT 1 FROM sqlite_master WHERE name = 'curiosity_person'"
        ) is None

        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS curiosity_person (
                curiosity_id INTEGER NOT NULL,
                person_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                attempts INTEGER NOT NULL DEFAULT 0,
                cooldown_until REAL NOT NULL DEFAULT 0,
                last_outcome TEXT,
                asked_at REAL,
                answered_at REAL,
                memory_id INTEGER,
                PRIMARY KEY (curiosity_id, person_id)
            )
            """
        )

        if created:
            self._seed_person_progress()

        self._ready = True

    def _seed_person_progress(self) -> None:

        """
        Migração: pergunta "pessoa" já aprendida cuja memória tem dono
        vira aprendida para aquela pessoa (não volta a ser perguntada).
        """

        try:

            self.db.execute(
                """
                INSERT OR IGNORE INTO curiosity_person(
                    curiosity_id, person_id, status, attempts,
                    last_outcome, asked_at, answered_at, memory_id)
                SELECT c.id, m.person_id, 'learned', c.attempts,
                       'learned', c.asked_at, c.answered_at, c.memory_id
                FROM curiosities c
                JOIN memories m ON m.id = c.memory_id
                WHERE c.kind = 'pessoa' AND c.person_id IS NULL
                AND c.status = 'learned' AND m.person_id IS NOT NULL
                """
            )

        except Exception:
            # Banco sem memories (testes): nada a semear.
            pass

    # ---------------------------------------------------------
    # Por pessoa (F4 R2)
    # ---------------------------------------------------------

    def get_person(
        self,
        item_id: int,
        person_id: int
    ):

        self.ensure_table()

        return self.db.fetchone(
            """
            SELECT * FROM curiosity_person
            WHERE curiosity_id = ? AND person_id = ?
            """,
            (item_id, person_id)
        )

    def update_person(
        self,
        item_id: int,
        person_id: int,
        **fields
    ) -> None:

        self.ensure_table()

        allowed = {
            "status", "attempts", "cooldown_until", "last_outcome",
            "asked_at", "answered_at", "memory_id",
        }

        fields = {
            key: value
            for key, value in fields.items()
            if key in allowed
        }

        self.db.execute(
            """
            INSERT OR IGNORE INTO curiosity_person(curiosity_id, person_id)
            VALUES(?, ?)
            """,
            (item_id, person_id)
        )

        if fields:

            self.db.execute(
                f"""
                UPDATE curiosity_person
                SET {', '.join(f'{key} = ?' for key in fields)}
                WHERE curiosity_id = ? AND person_id = ?
                """,
                (*fields.values(), item_id, person_id)
            )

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

        """
        Abertas e fora do cooldown, menos tentativas primeiro. Modelos
        "pessoa" (sem person_id) só com alguém reconhecido, pelo
        andamento com aquela pessoa (per_person=True no item).
        """

        self.ensure_table()

        now = time.time() if now is None else now

        rows = self.db.fetchall(
            """
            SELECT * FROM curiosities
            WHERE (person_id IS NULL OR person_id = ?)
            AND status = 'open'
            ORDER BY attempts ASC, id ASC
            """,
            (person_id,)
        )

        items = []

        for row in rows:

            item = dict(row)
            template = item["kind"] == "pessoa" and item["person_id"] is None

            if template:

                if person_id is None:
                    continue

                progress = self.get_person(item["id"], person_id)

                if progress is not None and (
                    progress["status"] != "open"
                    or float(progress["cooldown_until"]) > now
                ):
                    continue

                item["attempts"] = int(progress["attempts"]) if progress else 0
                item["per_person"] = True
                item["target_person_id"] = person_id

            else:

                if item["status"] != "open" or float(item["cooldown_until"]) > now:
                    continue

                item["per_person"] = False
                item["target_person_id"] = item["person_id"]

            items.append(item)

        items.sort(key=lambda item: (int(item["attempts"]), int(item["id"])))

        return items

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

    def last_asked(self) -> dict | None:
        """Última pergunta feita (WebUI, F5.9)."""

        self.ensure_table()

        row = self.db.fetchone(
            """
            SELECT key, question, asked_at, last_outcome, status, attempts
            FROM curiosities
            WHERE asked_at IS NOT NULL
            ORDER BY asked_at DESC
            LIMIT 1
            """
        )

        return dict(row) if row is not None else None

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
