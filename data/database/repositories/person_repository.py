"""
Pessoas e embeddings de rosto (F4.1).

- persons: quem o Cosmo conhece. provisional=1 é um "visitante N" (rosto
  recorrente ainda sem nome); ao ganhar nome é promovido e mantém o id
  (memórias e histórico continuam ligados ao mesmo person_id). O nome
  não é chave: pode haver dois "Gabriel", cada um com seu id.
- face_embeddings: vetores SFace (128 float32, normalizados) da pessoa.
  Só o vetor: nenhuma foto é guardada.

As tabelas antigas faces/users ficam como estão (não usadas aqui).
A migração (ensure_schema) é idempotente e só cria o que falta.
"""

import time

import numpy as np

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.data.database.database import (
    db as default_db
)


EMBEDDING_DTYPE = np.float32


def _to_blob(vector) -> bytes:

    return np.asarray(vector, dtype=EMBEDDING_DTYPE).reshape(-1).tobytes()


def _from_blob(blob) -> np.ndarray:

    return np.frombuffer(blob, dtype=EMBEDDING_DTYPE).copy()


class PersonRepository:

    def __init__(
        self,
        database=None
    ):

        self.db = database or default_db
        self._schema_ready = False
        # Muda a cada escrita: a galeria em memória recarrega quando muda.
        self.version = 0

    def ensure_schema(self) -> bool:

        if self._schema_ready:
            return True

        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS persons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                provisional INTEGER NOT NULL DEFAULT 0,
                created_at REAL,
                updated_at REAL,
                last_seen REAL,
                sightings INTEGER NOT NULL DEFAULT 0,
                asked_at REAL,
                ask_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS face_embeddings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_id INTEGER NOT NULL,
                embedding BLOB NOT NULL,
                quality REAL,
                source TEXT,
                created_at REAL,
                FOREIGN KEY(person_id) REFERENCES persons(id)
                    ON DELETE CASCADE
            )
            """
        )

        self.db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_face_embeddings_person
            ON face_embeddings(person_id)
            """
        )

        # R2 (intimidade e cumprimento por pessoa): colunas novas,
        # acrescentadas só se faltarem.
        columns = {
            row["name"]
            for row in self.db.fetchall("PRAGMA table_info(persons)")
        }

        for name, ddl in (
            ("intimacy", "REAL NOT NULL DEFAULT 0"),
            ("intimacy_day", "TEXT"),
            ("intimacy_today", "REAL NOT NULL DEFAULT 0"),
            ("last_interaction", "REAL"),
            ("last_greeted", "REAL"),
        ):

            if name in columns:
                continue

            try:

                self.db.execute(
                    f"ALTER TABLE persons ADD COLUMN {name} {ddl}"
                )

            except Exception as error:

                # Outra thread criou antes (corrida): segue.
                if "duplicate column" in str(error).lower():
                    continue

                raise

            logger.info(f"Pessoas: coluna {name} criada (migração)")

            if name == "intimacy":
                self._seed_intimacy()

        self._schema_ready = True

    def _seed_intimacy(self) -> None:

        """
        Só quando a coluna nasce: quem já tem nome começa em
        people.seed_named_intimacy (padrão 55, "amigo"); visitantes em 0.
        """

        try:

            from cosmo.core.config.settings_manager import config

            seed = float(
                config.get("people", "seed_named_intimacy", default=55)
            )

        except Exception:
            seed = 55.0

        cursor = self.db.execute(
            "UPDATE persons SET intimacy = ? WHERE provisional = 0",
            (seed,)
        )

        logger.info(
            f"Pessoas: intimidade inicial {seed:g} para "
            f"{cursor.rowcount} pessoa(s) com nome (migração)"
        )

        return True

    def _touch(self) -> None:

        self.version += 1

    # ---------------------------------------------------------
    # Pessoas
    # ---------------------------------------------------------

    def create(
        self,
        name: str,
        provisional: bool = False,
        now: float | None = None
    ) -> int:

        self.ensure_schema()

        now = time.time() if now is None else now

        cursor = self.db.execute(
            """
            INSERT INTO persons(name, provisional, created_at, updated_at,
                                last_seen, sightings)
            VALUES(?, ?, ?, ?, ?, 1)
            """,
            (name, 1 if provisional else 0, now, now, now)
        )

        self._touch()

        return int(cursor.lastrowid)

    def get(self, person_id: int) -> dict | None:

        self.ensure_schema()

        row = self.db.fetchone(
            "SELECT * FROM persons WHERE id = ?",
            (int(person_id),)
        )

        return dict(row) if row else None

    def list(self) -> list[dict]:

        self.ensure_schema()

        rows = self.db.fetchall(
            """
            SELECT p.*, COUNT(e.id) AS samples
            FROM persons p
            LEFT JOIN face_embeddings e ON e.person_id = p.id
            GROUP BY p.id
            ORDER BY p.provisional, p.last_seen DESC
            """
        )

        people = [dict(row) for row in rows]

        try:

            counts = {
                int(row["person_id"]): int(row["n"])
                for row in self.db.fetchall(
                    """
                    SELECT person_id, COUNT(*) AS n FROM memories
                    WHERE person_id IS NOT NULL GROUP BY person_id
                    """
                )
            }

        except Exception:
            counts = {}

        for person in people:
            person["memories"] = counts.get(int(person["id"]), 0)

        return people

    def set_intimacy(
        self,
        person_id: int,
        value: float,
        day: str,
        today: float,
        last_interaction: float | None
    ) -> None:

        self.ensure_schema()

        self.db.execute(
            """
            UPDATE persons
            SET intimacy = ?, intimacy_day = ?, intimacy_today = ?,
                last_interaction = ?
            WHERE id = ?
            """,
            (float(value), day, float(today), last_interaction, int(person_id))
        )

    def mark_greeted(
        self,
        person_id: int,
        now: float
    ) -> None:

        self.ensure_schema()

        self.db.execute(
            "UPDATE persons SET last_greeted = ? WHERE id = ?",
            (now, int(person_id))
        )

    def rename(
        self,
        person_id: int,
        name: str,
        now: float | None = None
    ) -> None:

        """Dá o nome e promove (provisional=0), mantendo o id."""

        self.ensure_schema()

        self.db.execute(
            """
            UPDATE persons SET name = ?, provisional = 0, updated_at = ?
            WHERE id = ?
            """,
            (name, time.time() if now is None else now, int(person_id))
        )

        self._touch()

    # Tabelas de outros módulos com person_id (memória F3.6, curiosidade
    # F3.8): seguem a pessoa no merge e somem junto no delete.
    LINKED_TABLES = ("memories", "curiosities", "curiosity_person")

    def _linked(
        self,
        query: str,
        params: tuple
    ) -> None:

        for table in self.LINKED_TABLES:

            try:
                self.db.execute(query.format(table=table), params)

            except Exception as error:

                # Banco sem a tabela (testes, módulo ainda não usado).
                logger.debug(f"Pessoas: {table} não atualizada: {error}")

    def delete(self, person_id: int) -> None:

        """Apaga a pessoa, os embeddings e as memórias/curiosidades dela."""

        self.ensure_schema()

        self.db.execute(
            "DELETE FROM face_embeddings WHERE person_id = ?",
            (int(person_id),)
        )

        self._linked(
            "DELETE FROM {table} WHERE person_id = ?",
            (int(person_id),)
        )

        self.db.execute(
            "DELETE FROM persons WHERE id = ?",
            (int(person_id),)
        )

        self._touch()

    def merge_into(
        self,
        source_id: int,
        target_id: int
    ) -> None:

        """
        Junta source em target (só por ação explícita, nunca pelo nome):
        embeddings e memórias passam para target; source some.
        """

        self.ensure_schema()

        source = self.get(source_id)
        target = self.get(target_id)

        if not source or not target or source_id == target_id:
            return

        self.db.execute(
            "UPDATE face_embeddings SET person_id = ? WHERE person_id = ?",
            (int(target_id), int(source_id))
        )

        # OR IGNORE: o andamento da curiosidade é por (pergunta, pessoa);
        # o que já existia em target fica e o de source é descartado.
        self._linked(
            "UPDATE OR IGNORE {table} SET person_id = ? WHERE person_id = ?",
            (int(target_id), int(source_id))
        )

        self._linked(
            "DELETE FROM {table} WHERE person_id = ?",
            (int(source_id),)
        )

        self.db.execute(
            """
            UPDATE persons
            SET sightings = sightings + ?,
                last_seen = max(coalesce(last_seen, 0), ?)
            WHERE id = ?
            """,
            (
                int(source.get("sightings") or 0),
                float(source.get("last_seen") or 0),
                int(target_id)
            )
        )

        self.db.execute(
            "DELETE FROM persons WHERE id = ?",
            (int(source_id),)
        )

        self._touch()

    def seen(
        self,
        person_id: int,
        now: float,
        new_sighting: bool = False
    ) -> None:

        self.ensure_schema()

        self.db.execute(
            """
            UPDATE persons
            SET last_seen = ?, sightings = sightings + ?
            WHERE id = ?
            """,
            (now, 1 if new_sighting else 0, int(person_id))
        )

    def mark_asked(
        self,
        person_id: int,
        now: float
    ) -> None:

        self.ensure_schema()

        self.db.execute(
            """
            UPDATE persons SET asked_at = ?, ask_count = ask_count + 1
            WHERE id = ?
            """,
            (now, int(person_id))
        )

    def next_visitor_name(self) -> str:

        """Menor "visitante N" livre."""

        self.ensure_schema()

        used = set()

        for row in self.db.fetchall(
            "SELECT name FROM persons WHERE name LIKE 'visitante %'"
        ):

            tail = str(row["name"])[len("visitante "):]

            if tail.isdigit():
                used.add(int(tail))

        number = 1

        while number in used:
            number += 1

        return f"visitante {number}"

    def provisional_overflow(
        self,
        limit: int
    ) -> list[int]:

        """Provisórias além do limite (as vistas há mais tempo)."""

        self.ensure_schema()

        rows = self.db.fetchall(
            """
            SELECT id FROM persons WHERE provisional = 1
            ORDER BY coalesce(last_seen, 0) DESC, id DESC
            """
        )

        return [int(row["id"]) for row in rows[max(int(limit), 0):]]

    # ---------------------------------------------------------
    # Embeddings
    # ---------------------------------------------------------

    def add_embeddings(
        self,
        person_id: int,
        vectors,
        quality=None,
        source: str = "auto",
        now: float | None = None,
        max_per_person: int | None = None
    ) -> int:

        self.ensure_schema()

        now = time.time() if now is None else now
        added = 0

        for index, vector in enumerate(vectors):

            q = None

            if quality is not None:
                q = float(quality[index])

            self.db.execute(
                """
                INSERT INTO face_embeddings(person_id, embedding, quality,
                                            source, created_at)
                VALUES(?, ?, ?, ?, ?)
                """,
                (int(person_id), _to_blob(vector), q, source, now)
            )

            added += 1

        if max_per_person:

            # Teto por pessoa: saem as amostras mais antigas.
            self.db.execute(
                """
                DELETE FROM face_embeddings
                WHERE person_id = ? AND id NOT IN (
                    SELECT id FROM face_embeddings WHERE person_id = ?
                    ORDER BY id DESC LIMIT ?
                )
                """,
                (int(person_id), int(person_id), int(max_per_person))
            )

        self._touch()

        return added

    def count_embeddings(self, person_id: int) -> int:

        self.ensure_schema()

        row = self.db.fetchone(
            "SELECT COUNT(*) AS n FROM face_embeddings WHERE person_id = ?",
            (int(person_id),)
        )

        return int(row["n"]) if row else 0

    def gallery(self) -> tuple[list[dict], np.ndarray, np.ndarray]:

        """
        (pessoas, ids por linha, matriz N x D) para comparar de uma vez.
        """

        self.ensure_schema()

        persons = [
            dict(row)
            for row in self.db.fetchall("SELECT * FROM persons")
        ]

        rows = self.db.fetchall(
            "SELECT person_id, embedding FROM face_embeddings ORDER BY id"
        )

        if not rows:

            return persons, np.zeros(0, dtype=np.int64), np.zeros(
                (0, 0),
                dtype=EMBEDDING_DTYPE
            )

        ids = np.array([int(row["person_id"]) for row in rows], dtype=np.int64)
        matrix = np.vstack([_from_blob(row["embedding"]) for row in rows])

        return persons, ids, matrix


person_repository = PersonRepository()
