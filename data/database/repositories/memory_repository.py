"""
Memórias persistentes (F3.5/F3.6/F3.8).

- person_id: dono da memória (NULL = global, até existir a F4.1). O
  user_id antigo continua sendo o usuário padrão (listar/apagar por voz);
- memories_fts: índice SQLite FTS5 (external content) sobre o texto,
  mantido por triggers, para buscar memórias relevantes à fala.

A migração (ensure_schema) é idempotente e só ACRESCENTA: coluna nova,
tabela virtual, triggers e índice. Nada é apagado.
"""

import re
import unicodedata

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.data.database.database import (
    db as default_db
)


# Palavras que não ajudam a achar memória (já sem acento).
STOPWORDS = frozenset({
    "que", "qual", "quais", "quem", "como", "onde", "quando", "porque",
    "por", "para", "pra", "pro", "com", "sem", "uma", "uns", "umas",
    "dos", "das", "nos", "nas", "num", "numa", "aos", "isso", "isto",
    "esse", "essa", "este", "esta", "aquele", "aquela", "ele", "ela",
    "eles", "elas", "voce", "voces", "meu", "minha", "seu", "sua",
    "nosso", "nossa", "mas", "mais", "muito", "muita", "tem", "ter",
    "ser", "sao", "foi", "era", "vai", "vou", "tao", "tava",
    "estou", "sim", "nao", "aqui", "ali", "entao",
    "tambem", "sabe", "acho", "cosmo", "ola", "hoje", "agora",
    "coisa", "coisas", "gente", "fala", "falar", "diz", "dizer",
})

MAX_QUERY_TERMS = 8


def _plain(text: str) -> str:

    text = unicodedata.normalize("NFD", (text or "").lower())

    return "".join(
        char
        for char in text
        if unicodedata.category(char) != "Mn"
    )


def fts_query(text: str) -> str:

    """
    Fala -> consulta FTS5 segura ("cachorr"* OR "chama"*): só palavras
    entre aspas (nada de sintaxe vinda da fala), sem stopwords, com um
    prefixo simples para plural/singular.
    """

    terms = []

    for word in re.findall(r"[a-z0-9]+", _plain(text)):

        if len(word) < 3 or word in STOPWORDS:
            continue

        stem = word[:-1] if len(word) >= 5 else word

        if stem not in terms:
            terms.append(stem)

    return " OR ".join(
        f'"{term}"*'
        for term in terms[:MAX_QUERY_TERMS]
    )


class MemoryRepository:

    def __init__(
        self,
        database=None
    ):

        self.db = database or default_db
        self._schema_ready = False
        self.fts_enabled = False

    # ---------------------------------------------------------
    # Migração (idempotente, só acrescenta)
    # ---------------------------------------------------------

    def _columns(self, table: str) -> set:

        return {
            row["name"]
            for row in self.db.fetchall(f"PRAGMA table_info({table})")
        }

    def _exists(self, name: str) -> bool:

        return self.db.fetchone(
            "SELECT 1 FROM sqlite_master WHERE name = ?",
            (name,)
        ) is not None

    def ensure_schema(self) -> bool:

        if self._schema_ready:
            return True

        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                category TEXT,
                content TEXT,
                importance INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                person_id INTEGER,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
            """
        )

        if "person_id" not in self._columns("memories"):

            # NULL = memória global (F3.6 associa a pessoa depois).
            self.db.execute(
                "ALTER TABLE memories ADD COLUMN person_id INTEGER"
            )

            logger.info("Memórias: coluna person_id criada (migração)")

        self.db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_memories_category_person
            ON memories(category, person_id)
            """
        )

        try:
            self._ensure_fts()
            self.fts_enabled = True

        except Exception as error:

            # Sem FTS5 no SQLite: a busca cai no LIKE (mais fraca).
            logger.warning(
                f"Memórias: FTS5 indisponível ({error}); busca simples"
            )

            self.fts_enabled = False

        self._schema_ready = True

        return True

    def _ensure_fts(self) -> None:

        created = not self._exists("memories_fts")

        self.db.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                content,
                content='memories',
                content_rowid='id',
                tokenize='unicode61 remove_diacritics 2'
            )
            """
        )

        self.db.execute(
            """
            CREATE TRIGGER IF NOT EXISTS memories_fts_ai
            AFTER INSERT ON memories BEGIN
                INSERT INTO memories_fts(rowid, content)
                VALUES (new.id, new.content);
            END
            """
        )

        self.db.execute(
            """
            CREATE TRIGGER IF NOT EXISTS memories_fts_ad
            AFTER DELETE ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, content)
                VALUES ('delete', old.id, old.content);
            END
            """
        )

        self.db.execute(
            """
            CREATE TRIGGER IF NOT EXISTS memories_fts_au
            AFTER UPDATE OF content ON memories BEGIN
                INSERT INTO memories_fts(memories_fts, rowid, content)
                VALUES ('delete', old.id, old.content);
                INSERT INTO memories_fts(rowid, content)
                VALUES (new.id, new.content);
            END
            """
        )

        # Índice novo, ou fora de sincronia (memórias mexidas sem os
        # triggers): reconstrói a partir da tabela (não apaga memórias).
        indexed = self.db.fetchone(
            "SELECT COUNT(*) AS n FROM memories_fts_docsize"
        )["n"]

        total = self.db.fetchone(
            "SELECT COUNT(*) AS n FROM memories"
        )["n"]

        if created or indexed != total:

            self.db.execute(
                "INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')"
            )

            logger.info(
                "Memórias: índice FTS5 "
                + ("criado" if created else f"reconstruído ({indexed} != {total})")
                + " (migração)"
            )

    # ---------------------------------------------------------
    # Escrita e leitura
    # ---------------------------------------------------------

    def add_memory(
        self,
        user_id,
        category,
        content,
        importance=1,
        person_id=None
    ):

        self.ensure_schema()

        cursor = self.db.execute(
            """
            INSERT INTO memories(user_id, category, content, importance,
                                 person_id)
            VALUES(?, ?, ?, ?, ?)
            """,
            (user_id, category, content, importance, person_id)
        )

        return cursor.lastrowid

    def get_user_memories(self, user_id):

        self.ensure_schema()

        return self.db.fetchall(
            """
            SELECT * FROM memories
            WHERE user_id = ?
            ORDER BY created_at DESC
            """,
            (user_id,)
        )

    def get_memories_by_category(self, category):

        self.ensure_schema()

        return self.db.fetchall(
            """
            SELECT * FROM memories
            WHERE category = ?
            ORDER BY created_at DESC
            """,
            (category,)
        )

    def delete_memory(self, memory_id):

        self.ensure_schema()

        self.db.execute(
            "DELETE FROM memories WHERE id = ?",
            (memory_id,)
        )

    def memory_exists(
        self,
        user_id,
        content,
        person_id=None
    ):

        """Mesma memória da MESMA pessoa (ou global, com person_id None)."""

        self.ensure_schema()

        return self.db.fetchone(
            """
            SELECT id
            FROM memories
            WHERE user_id = ?
            AND lower(content) = lower(?)
            AND person_id IS ?
            LIMIT 1
            """,
            (
                user_id,
                content.strip(),
                person_id
            )
        ) is not None

    def scoped_memories(
        self,
        person_id=None,
        limit=50
    ):

        """
        Memórias de uma pessoa (person_id) ou só as globais (None), das
        mais importantes e novas para as outras.
        """

        self.ensure_schema()

        return self.db.fetchall(
            """
            SELECT * FROM memories
            WHERE person_id IS ?
            ORDER BY importance DESC, created_at DESC
            LIMIT ?
            """,
            (person_id, int(limit))
        )

    def delete_scoped(
        self,
        person_id=None
    ) -> int:

        """Apaga as memórias de uma pessoa (ou as globais)."""

        self.ensure_schema()

        cursor = self.db.execute(
            "DELETE FROM memories WHERE person_id IS ?",
            (person_id,)
        )

        return cursor.rowcount

    def get(self, memory_id):

        self.ensure_schema()

        return self.db.fetchone(
            "SELECT * FROM memories WHERE id = ?",
            (int(memory_id),)
        )

    def add_memory_if_new(
        self,
        user_id,
        category,
        content,
        importance=1,
        person_id=None
    ):

        """True se gravou (False: vazia ou repetida)."""

        return self.add_memory_if_new_id(
            user_id,
            category,
            content,
            importance,
            person_id
        ) is not None

    def add_memory_if_new_id(
        self,
        user_id,
        category,
        content,
        importance=1,
        person_id=None
    ):

        """id da memória nova (None: vazia ou repetida)."""

        content = (content or "").strip()

        if not content:
            return None

        if self.memory_exists(
            user_id,
            content,
            person_id
        ):
            return None

        return self.add_memory(
            user_id=user_id,
            category=category,
            content=content,
            importance=importance,
            person_id=person_id
        )

    def get_recent_memories(
        self,
        user_id,
        limit=5
    ):

        self.ensure_schema()

        return self.db.fetchall(
            """
            SELECT *
            FROM memories
            WHERE user_id = ?
            ORDER BY importance DESC, created_at DESC
            LIMIT ?
            """,
            (
                user_id,
                limit
            )
        )

    def search(
        self,
        text,
        limit=3,
        categories=None,
        exclude_categories=None,
        person_id=None
    ):

        """
        Memórias relevantes à fala (FTS5, bm25). Entram as globais
        (person_id NULL) e as da pessoa, se houver. [] sem termos úteis.
        """

        self.ensure_schema()

        query = fts_query(text)

        if not query:
            return []

        where = ["(m.person_id IS NULL OR m.person_id = ?)"]
        params = [person_id]

        if categories:
            where.append(
                f"m.category IN ({','.join('?' for _ in categories)})"
            )
            params.extend(categories)

        if exclude_categories:
            where.append(
                f"m.category NOT IN "
                f"({','.join('?' for _ in exclude_categories)})"
            )
            params.extend(exclude_categories)

        if self.fts_enabled:

            return self.db.fetchall(
                f"""
                SELECT m.*
                FROM memories_fts
                JOIN memories m ON m.id = memories_fts.rowid
                WHERE memories_fts MATCH ?
                AND {' AND '.join(where)}
                ORDER BY bm25(memories_fts), m.importance DESC
                LIMIT ?
                """,
                (query, *params, int(limit))
            )

        # Reserva sem FTS5: qualquer termo no texto.
        terms = [
            part.strip('"*')
            for part in query.split(" OR ")
        ]

        like = " OR ".join("lower(m.content) LIKE ?" for _ in terms)

        return self.db.fetchall(
            f"""
            SELECT m.* FROM memories m
            WHERE ({like}) AND {' AND '.join(where)}
            ORDER BY m.importance DESC, m.created_at DESC
            LIMIT ?
            """,
            (*[f"%{term}%" for term in terms], *params, int(limit))
        )


memory_repository = MemoryRepository()
