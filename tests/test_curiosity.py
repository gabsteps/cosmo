"""
F3.8 (curiosidade) + F3.9 (limites) + estrutura da F3.5/F3.6:

- marcações de dados ([aprendi: ...], [recusou]) saem da fala, com e sem
  streaming, e viram dados;
- migração da tabela memories idempotente e sem perder dados (person_id,
  FTS5 com as memórias antigas);
- busca FTS5 dos aprendizados (até 3, globais + da pessoa);
- lista de curiosidades: uma pergunta por vez, intervalo de 30-60 min,
  recusa/ignorada/"agora não" com cooldown, desistência, nada sensível;
- BehaviorEngine fazendo a pergunta com alguém presente;
- ResponseGenerator: pergunta pendente no prompt, aprendizado gravado e
  usado no turno seguinte; injeção geral de memórias desligada.

Sem rede e sem som (COSMO_DB_PATH = cópia temporária do banco).
"""

import asyncio
import random
import sqlite3
import tempfile
import threading

from datetime import datetime, timedelta
from pathlib import Path

from cosmo.cognition.response.speech_stream import SpeechStream, parse_data_tags

from cosmo.data.database.repositories.memory_repository import (
    MemoryRepository,
    fts_query,
)

from cosmo.data.database.repositories.curiosity_repository import CuriosityRepository

from cosmo.cognition.curiosity.curiosity_manager import (
    CuriosityManager,
    curiosity_manager,
)

from cosmo.cognition.memory.memory_filter import memory_filter

from cosmo.cognition.memory.memory_manager import memory_manager


TMP = Path(tempfile.mkdtemp(prefix="cosmo_curiosity_test_"))


class TempDB:
    """Mesma interface do Database (execute/fetchone/fetchall)."""

    def __init__(self, path):

        self.lock = threading.Lock()
        self.connection = sqlite3.connect(path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row

    def execute(self, query, params=()):

        with self.lock:
            cursor = self.connection.cursor()
            cursor.execute(query, params)
            self.connection.commit()
            return cursor

    def fetchone(self, query, params=()):

        with self.lock:
            return self.connection.execute(query, params).fetchone()

    def fetchall(self, query, params=()):

        with self.lock:
            return self.connection.execute(query, params).fetchall()


class Clock:
    def __init__(self):
        self.t = 2_000_000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class FakeMemory:
    def __init__(self):
        self.saved = []

    def save_memory(self, category, content, importance=3, person_id=None, **kw):
        self.saved.append((category, content, person_id))
        return len(self.saved)


CATALOG = TMP / "curiosities.yaml"

CATALOG.write_text(
    """
curiosities:
  - {key: a_cor, kind: casa, question: "Qual é a sua cor favorita?"}
  - {key: b_bicho, kind: casa, question: "Tem bicho aqui em casa?"}
  - {key: e_ruim, kind: alien, question: "Tipo inválido?"}
""",
    encoding="utf-8",
)

CFG = {
    "enabled": True,
    "behavior_id": "curiosidade",
    "interval_minutes": [30, 60],
    "decline_cooldown_minutes": 240,
    "ignored_cooldown_minutes": 90,
    "retry_days": {"ignored": 3, "declined": 14, "unclear": 2},
    "max_attempts": 2,
    "answer_window_seconds": 180,
}

_n = 0


def make_manager(memory=None):

    global _n
    _n += 1

    db = TempDB(TMP / f"cur_{_n}.db")
    clock = Clock()

    manager = CuriosityManager(
        cfg=dict(CFG),
        repository=CuriosityRepository(db),
        clock=clock,
        rng=random.Random(3),
        catalog_path=CATALOG,
        memory=memory or FakeMemory(),
    )

    return manager, clock, db


# ---------------------------------------------------------------------


def test_data_tags():

    text, tags = parse_data_tags(
        "Que legal! Thor é nome de herói.\n[aprendi: o cachorro se chama Thor]"
    )
    assert text == "Que legal! Thor é nome de herói.", text
    assert tags == [("aprendi", "o cachorro se chama Thor")], tags

    text, tags = parse_data_tags("Tá bom, sem problema! [recusou]")
    assert text == "Tá bom, sem problema!" and tags == [("recusou", "")]

    # Só "[nome:" ou "[nome]": parêntese e "[Aprendi que..." são texto.
    for raw in (
        "Olha (aprendi: x) ok",
        "[Aprendi que a Bia gosta]",
        "Lista [1] e [ok]",
    ):
        assert parse_data_tags(raw) == (raw, []), parse_data_tags(raw)

    assert parse_data_tags("Ok. [aprendi : Azul]") == ("Ok.", [("aprendi", "Azul")])

    # Sem fecho (corte por max_tokens/stream): nem fala nem dado.
    for raw in ("Ok. [aprendi: o cachorro se ch", "Ok. [apre", "Ok. [recusou"):
        assert parse_data_tags(raw) == ("Ok.", []), parse_data_tags(raw)

    async def stream():

        speech = SpeechStream()
        reply = (
            "[feliz] Uau, que nome legal! Eu ia chamar de Trovão. \n[apren",
            "di: o cachorro da casa se chama Thor]",
        )

        for chunk in reply:
            await speech.feed(chunk)

        await speech.finish()
        speech.close()

        spoken = [sentence async for sentence in speech.sentences()]

        return speech, spoken

    async def truncated():

        speech = SpeechStream()

        for chunk in (
            "[feliz] Que nome legal! Ele late muito alto? ",
            "[aprendi: o cachorro se ch",
        ):
            await speech.feed(chunk)

        await speech.finish(drop_partial=True)

        return speech

    cut = asyncio.run(truncated())
    assert cut.parts == ["Que nome legal!", "Ele late muito alto?"], cut.parts
    assert cut.data_tags == []

    speech, spoken = asyncio.run(stream())
    assert speech.emotion == "feliz"
    assert spoken == ["Uau, que nome legal!", "Eu ia chamar de Trovão."], spoken
    assert "aprend" not in speech.text
    assert speech.data_tags == [("aprendi", "o cachorro da casa se chama Thor")]


def test_migration_idempotent():

    path = TMP / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);
        CREATE TABLE memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            category TEXT,
            content TEXT,
            importance INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id)
        );
        INSERT INTO users(name) VALUES ('Gabriel');
        INSERT INTO memories(user_id, category, content, importance)
        VALUES (1, 'preference', 'Prefere respostas curtas.', 3),
               (1, 'explicit', 'O cachorro da casa se chama Thor.', 5);
        """
    )
    old.commit()
    old.close()

    for _ in range(2):
        repo = MemoryRepository(TempDB(path))
        repo.ensure_schema()
        repo.ensure_schema()

        assert repo.fts_enabled
        cols = repo._columns("memories")
        assert "person_id" in cols, cols

        rows = repo.db.fetchall("SELECT * FROM memories ORDER BY id")
        assert len(rows) == 2 and rows[0]["person_id"] is None

        # Memória antiga achada pelo índice criado na migração.
        found = repo.search("e o cachorro, qual é o nome dele?")
        assert [row["id"] for row in found] == [2], found

    # Índice fora de sincronia (contagem diferente): reconstrói.
    repo.db.execute("INSERT INTO memories_fts(memories_fts) VALUES ('delete-all')")
    assert repo.search("cachorro") == []
    repo = MemoryRepository(TempDB(path))
    repo.ensure_schema()
    assert [row["id"] for row in repo.search("cachorro")] == [2]

    # Triggers: nova entra, apagada sai, pessoa filtra.
    repo.add_memory(1, "learned", "A cor favorita é azul.", 4)
    repo.add_memory(1, "learned", "O Thor gosta de bolinha azul.", 4, person_id=7)

    assert [r["content"] for r in repo.search("azul", categories=("learned",))] == [
        "A cor favorita é azul."
    ]
    assert len(repo.search("azul", categories=("learned",), person_id=7)) == 2

    repo.delete_memory(2)
    assert repo.search("cachorro") == []
    assert repo.db.fetchone("SELECT COUNT(*) AS n FROM memories")["n"] == 3

    # Fala só com stopwords/sintaxe estranha: consulta vazia ou segura.
    assert fts_query("o que é isso?") == ""
    assert '"' not in fts_query('cachorro" OR *').replace('"cachorr"*', "")
    assert repo.search('cachorro" OR NEAR(') == []


def test_memory_filter_structural():

    # Sem filtro de dados sensíveis: só vazio, curto ou ruído caem.
    for text in ("", "   ", "hum", "sei lá.", "não sei"):
        assert not memory_filter.is_valid({"content": text}, min_length=3), text

    for text in ("Azul", "O cachorro da casa se chama Thor.", "Minha senha é 123"):
        assert memory_filter.is_valid({"content": text}, min_length=3), text

    # O mínimo geral (banco) continua valendo sem min_length.
    assert not memory_filter.is_valid({"content": "Azul"})
    assert not hasattr(memory_filter, "is_sensitive")


def test_catalog_and_one_at_a_time():

    manager, clock, db = make_manager()

    item = manager.next_question()
    keys = {row["key"] for row in db.fetchall("SELECT key FROM curiosities")}

    # Tipo inválido nunca entra.
    assert keys == {"a_cor", "b_bicho"}, keys
    assert item is not None and item["key"] in keys

    # Sincronizar de novo não duplica.
    assert manager.sync_catalog() == 0
    assert manager.add_item("x", "alien", "Pergunta de tipo inválido?") is False
    assert manager.add_item("x", "casa", "   ") is False

    manager.mark_asked(item, "Ei, qual é a sua cor favorita?")
    assert manager.pending["key"] == item["key"]

    # Uma por vez, e o intervalo fica entre 30 e 60 min.
    assert manager.next_question() is None
    gap = manager.next_allowed_at - clock()
    assert 30 * 60 <= gap <= 60 * 60, gap

    prompt = manager.pending_prompt()
    assert "[aprendi:" in prompt and "[recusou]" in prompt
    assert "cor favorita" in prompt

    # Aprendeu: vira memória learned e a pergunta não volta mais.
    assert manager.on_learned("a cor favorita do Gabriel é verde") is True
    assert manager._memory.saved == [
        ("learned", "a cor favorita do Gabriel é verde", None)
    ]
    assert manager.pending is None and manager.pending_prompt() == ""

    row = db.fetchone("SELECT * FROM curiosities WHERE key = ?", (item["key"],))
    assert row["status"] == "learned" and row["memory_id"] == 1

    clock.advance(61 * 60)
    other = manager.next_question()
    assert other is not None and other["key"] != item["key"]

    # Estado global persiste (reinício não pergunta antes da hora).
    again = CuriosityManager(
        cfg=dict(CFG),
        repository=manager.repo,
        clock=clock,
        catalog_path=CATALOG,
        memory=FakeMemory(),
    )
    manager.mark_asked(other, other["question"])
    assert again.next_question() is None


def test_decline_ignore_and_limits():

    manager, clock, db = make_manager()

    # (lê o "manager" atual da função: ele é trocado no fim.)
    def ask():
        item = manager.next_question()
        assert item is not None, manager.snapshot()
        manager.mark_asked(item, item["question"])
        return item

    # [recusou]: a curiosidade esfria 4 h e a pergunta só volta em 14 dias.
    first = ask()
    manager.on_declined()
    assert manager.pending is None and manager.last_outcome == "declined"
    assert manager.next_allowed_at - clock() >= 240 * 60
    row = db.fetchone("SELECT * FROM curiosities WHERE id = ?", (first["id"],))
    assert row["cooldown_until"] - clock() >= 14 * 86400 - 1

    clock.advance(239 * 60)
    assert manager.next_question() is None
    clock.advance(2 * 60)

    # Ignorada (janela de resposta passou): 90 min de pausa.
    second = ask()
    assert second["id"] != first["id"]
    clock.advance(181)
    assert manager.pending_prompt() == ""
    assert manager.last_outcome == "ignored"
    assert manager.next_allowed_at - clock() >= 90 * 60 - 181

    # Fim da sessão da pergunta sem ninguém responder = ignorada; com
    # "fica quieto"/"agora não" = recusada.
    clock.advance(3 * 86400 + 60)
    third = ask()
    manager.on_session_ended(
        {"behavior": "curiosidade", "reason": "no_speech"}, [{"user": "", "cosmo": "?"}]
    )
    assert manager.last_outcome == "ignored"

    # Max 2 tentativas: a segunda ignorada desiste da pergunta.
    row = db.fetchone("SELECT * FROM curiosities WHERE id = ?", (third["id"],))
    assert row["attempts"] == 2 and row["status"] == "dropped", dict(row)

    # Sessão de outro comportamento não mexe na pendente.
    clock.advance(15 * 86400)
    fourth = ask()
    manager.on_session_ended({"behavior": "tedio", "reason": "quiet"}, [])
    assert manager.pending is not None

    # "Agora não, Cosmo": encerra a pendente e esfria.
    manager.snooze("quiet")
    assert manager.pending is None and manager.last_outcome == "declined"
    assert manager.next_question() is None
    assert manager.next_allowed_at - clock() >= 240 * 60

    # Sem pendente, "fica quieto" também esfria (nunca antecipa).
    before = manager.next_allowed_at
    manager.snooze("pause")
    assert manager.next_allowed_at >= before

    # "agora não, cosmo" é frase de encerramento calado (quiet).
    from cosmo.cognition.conversation.end_phrases import KIND_QUIET, end_phrase_matcher

    assert end_phrase_matcher.match("Agora não, Cosmo.") == KIND_QUIET

    # As duas perguntas válidas já desistiram: a lista acabou.
    clock.advance(30 * 86400)
    assert manager.next_question() is None
    assert manager.repo.counts() == {"dropped": 2}, manager.repo.counts()

    # Resposta curta vale; vazia vira "sem resposta clara" (não desiste).
    manager, clock, db = make_manager()
    short = ask()
    assert manager.on_learned("Azul") is True
    assert manager._memory.saved[-1][:2] == ("learned", "Azul")

    clock.advance(61 * 60)
    empty = ask()
    assert manager.on_learned("") is False
    assert manager.pending is None and manager.last_outcome == "unclear"
    row = db.fetchone("SELECT * FROM curiosities WHERE id = ?", (empty["id"],))
    assert row["status"] == "open" and row["cooldown_until"] - clock() >= 2 * 86400 - 1

    # [aprendi] sem pergunta pendente é ignorado.
    assert manager.on_learned("o Thor late muito à noite") is False

    # Desligada: nada.
    off = CuriosityManager(
        cfg=dict(CFG, enabled=False),
        repository=manager.repo,
        clock=clock,
        catalog_path=CATALOG,
    )
    assert off.next_question() is None


def test_catalog_sync():

    manager, clock, db = make_manager()
    manager.load()

    asked = manager.next_question()
    manager.mark_asked(asked, asked["question"])
    other = ({"a_cor", "b_bicho"} - {asked["key"]}).pop()

    edited = TMP / "edited.yaml"
    edited.write_text(
        f"""
curiosities:
  - {{key: {asked["key"]}, kind: casa, question: "Texto novo da já perguntada?"}}
  - {{key: f_planta, kind: casa, question: "Tem planta aqui?"}}
""",
        encoding="utf-8",
    )

    manager.catalog_path = edited
    assert manager.sync_catalog() == 1

    rows = {row["key"]: row for row in db.fetchall("SELECT * FROM curiosities")}

    # Já perguntada não muda; nunca perguntada que sumiu: desativada.
    assert rows[asked["key"]]["question"] == asked["question"]
    assert rows[other]["status"] == "disabled"
    assert rows["f_planta"]["status"] == "open"

    # Volta ao YAML com texto novo: reativada e atualizada.
    edited.write_text(
        f"""
curiosities:
  - {{key: {other}, kind: pessoa, question: "Pergunta reescrita?"}}
  - {{key: f_planta, kind: casa, question: "Tem planta aqui? Ela tem nome?"}}
""",
        encoding="utf-8",
    )

    assert manager.sync_catalog() == 0
    rows = {row["key"]: row for row in db.fetchall("SELECT * FROM curiosities")}
    assert rows[other]["status"] == "open"
    assert rows[other]["question"] == "Pergunta reescrita?"
    assert rows["f_planta"]["question"] == "Tem planta aqui? Ela tem nome?"
    assert rows[asked["key"]]["status"] == "open"  # já perguntada fica


def test_generator():

    from cosmo.cognition.curiosity.curiosity_generator import (
        STATE_DAY,
        CuriosityGenerator,
        is_duplicate,
        parse_questions,
    )

    raw = (
        '```json\n[{"kind": "casa", "question": "Do que a Mel gosta de brincar"},'
        ' {"kind": "alien", "question": "Tipo errado aqui?"},'
        ' {"kind": "pessoa", "question": "Oi?"},'
        ' {"kind": "palavra", "question": "O que é [x]?"}]\n```'
    )
    assert parse_questions(raw) == [("casa", "Do que a Mel gosta de brincar?")]
    assert parse_questions("nada") == [] and parse_questions("[]") == []
    assert parse_questions(
        '{"perguntas": [{"kind": "visto", "question": "O que tem no quintal?"}]}'
    ) == [("visto", "O que tem no quintal?")]

    assert is_duplicate("Qual é a sua cor favorita??", ["Qual é a sua cor favorita?"])
    assert is_duplicate("E a sua cor favorita, qual é?", ["Qual é a sua cor favorita?"])
    assert not is_duplicate(
        "Do que a Mel gosta de brincar?", ["Qual é a sua cor favorita?"]
    )

    manager, clock, db = make_manager()
    manager.load()

    moment = {"now": datetime(2026, 12, 7, 3, 30)}
    reflection = {"day": "2026-12-06"}
    calls = []
    reply = {
        "text": (
            '[{"kind": "casa", "question": "Do que a Mel gosta de brincar?"},'
            ' {"kind": "pessoa", "question": "Qual é a sua cor favorita?"},'
            ' {"kind": "casa", "question": "A Mel dorme onde?"},'
            ' {"kind": "palavra", "question": "O que quer dizer miau?"},'
            ' {"kind": "visto", "question": "Quem dá comida pra Mel?"}]'
        )
    }

    async def llm(messages):
        calls.append(messages)
        if isinstance(reply["text"], Exception):
            raise reply["text"]
        return reply["text"]

    sources = {"value": (["Tem uma gata chamada Mel."], ["a Mel dormiu no sofá"])}

    gen = CuriosityGenerator(
        manager=manager,
        cfg={"max_new": 3, "max_active": 40, "hour": 4},
        clock=clock,
        now_fn=lambda: moment["now"],
        llm=llm,
        reflection_day=lambda: reflection["day"],
        sources=lambda: sources["value"],
    )

    # Antes das 4h, ou antes da reflexão do dia: nada.
    assert asyncio.run(gen.maybe_generate()) is None
    moment["now"] = datetime(2026, 12, 7, 4, 5)
    assert asyncio.run(gen.maybe_generate()) is None and calls == []

    reflection["day"] = "2026-12-07"
    added = asyncio.run(gen.maybe_generate())

    # A repetida sai; no máximo 3 novas, com origem llm.
    questions = [item["question"] for item in added]
    assert questions == [
        "Do que a Mel gosta de brincar?",
        "A Mel dorme onde?",
        "O que quer dizer miau?",
    ], questions
    rows = db.fetchall("SELECT * FROM curiosities WHERE source = 'llm'")
    assert len(rows) == 3 and all(row["status"] == "open" for row in rows)
    assert "Tem uma gata chamada Mel." in calls[0][1]["content"]
    assert "Qual é a sua cor favorita?" in calls[0][1]["content"]

    # Uma vez por dia.
    assert asyncio.run(gen.maybe_generate()) is None and len(calls) == 1
    assert (
        db.fetchone("SELECT value FROM system_state WHERE key = ?", (STATE_DAY,))[
            "value"
        ]
        == "2026-12-07"
    )

    # LLM fora: nada, sem erro; e o dia não repete.
    moment["now"] = datetime(2026, 12, 8, 5, 0)
    reflection["day"] = "2026-12-08"
    reply["text"] = RuntimeError("nenhum LLM remoto disponível")
    assert asyncio.run(gen.maybe_generate()) == []
    assert gen.last_result["mode"] == "error"

    # Sem nada aprendido nem conversado: nem chama o LLM.
    moment["now"] = datetime(2026, 12, 9, 5, 0)
    reflection["day"] = "2026-12-09"
    sources["value"] = ([], [])
    before = len(calls)
    assert asyncio.run(gen.maybe_generate()) == [] and len(calls) == before

    # Teto de perguntas abertas: as mais tentadas/velhas saem.
    open_before = db.fetchone(
        "SELECT COUNT(*) AS n FROM curiosities WHERE status = 'open'"
    )["n"]
    assert open_before == 5, open_before
    assert manager.repo.retire_excess(3) == 2
    assert (
        db.fetchone("SELECT COUNT(*) AS n FROM curiosities WHERE status = 'open'")["n"]
        == 3
    )

    # A sincronização do YAML não reabre as aposentadas.
    manager.sync_catalog()
    assert (
        db.fetchone("SELECT COUNT(*) AS n FROM curiosities WHERE status = 'open'")["n"]
        == 3
    )


def test_behavior_engine_asks():

    from cosmo.cognition.behavior.behavior_engine import BehaviorEngine
    from cosmo.cognition.behavior.catalog import load_catalog
    from cosmo.core.runtime.runtime_state import runtime_state

    catalog = load_catalog()
    curious = next(item for item in catalog if item.id == "curiosidade")

    assert curious.conditions == {
        "present": True,
        "min_silence_s": 600,
        "curiosity": True,
    }, curious.conditions
    assert "{pergunta}" in curious.instruction

    manager, clock, db = make_manager()
    base = datetime(2026, 12, 7, 15, 0)

    spoken = []
    instructions = []

    async def llm(behavior):
        instructions.append(behavior.instruction)
        return None  # LLM fora: usa a pergunta da lista

    engine = BehaviorEngine(
        cfg={"tick_seconds": 1, "startup_grace_seconds": 0, "max_per_hour": 6},
        catalog=[curious],
        clock=clock,
        now_fn=lambda: base + timedelta(seconds=clock() - 2_000_000.0),
        state_path=TMP / "engine.json",
        speaker=lambda behavior, text, emotion: spoken.append(text),
        llm=llm,
        sysinfo=lambda: (None, None),
        rng=random.Random(1),
        weights=lambda: {},
        curiosity=manager,
    )

    runtime_state.set_idle()

    # Ninguém presente: não pergunta.
    engine.last_activity_at = clock() - 3600
    assert asyncio.run(engine.tick()) is None

    engine.present = True
    picked = asyncio.run(engine.tick())
    assert picked is not None and picked.id == "curiosidade", engine.last_block
    assert spoken[0] in ("Qual é a sua cor favorita?", "Tem bicho aqui em casa?")
    assert spoken[0] in instructions[0] and "{pergunta}" not in instructions[0]
    assert manager.pending is not None and manager.pending["spoken"] == spoken[0]

    # Uma por vez: com a pendente e no intervalo, nada.
    engine.last_behavior_id = None
    engine.last_run.clear()
    engine.last_activity_at = clock() - 3600
    clock.advance(200)
    assert asyncio.run(engine.tick()) is None
    assert len(spoken) == 1

    # Horário silencioso: nada, mesmo com pergunta disponível.
    clock.advance(2 * 3600)
    assert manager.next_question() is not None
    night = datetime(2026, 12, 7, 23, 30)
    engine.now_fn = lambda: night
    engine.last_activity_at = clock() - 3600
    assert asyncio.run(engine.tick()) is None and engine.last_block == "quiet_hours"


def test_response_generator_learns():

    from cosmo.cognition.response.response_generator import response_generator
    from cosmo.cognition.conversation.conversation_manager import conversation_manager
    from cosmo.core.config.settings_manager import config

    class Mock:
        def __init__(self, text):
            self.text = text
            self.messages = None

        async def generate(self, messages):
            self.messages = messages
            return self.text

    def systems(messages):
        return "\n".join(m["content"] for m in messages if m["role"] == "system")

    conversation_manager.clear()
    memory_manager.clear_user_memory()

    # Pergunta pendente na curiosidade global (relógio real).
    item = curiosity_manager.next_question()
    if item is None:
        curiosity_manager.next_allowed_at = 0.0
        item = curiosity_manager.next_question()
    assert item is not None, curiosity_manager.snapshot()
    curiosity_manager.mark_asked(item, "Tem algum bicho de estimação aqui em casa?")

    llm = Mock(
        "[feliz] Thor! Que nome de herói! Ele late muito?\n"
        "[aprendi: o cachorro da casa se chama Thor]"
    )

    reply = asyncio.run(
        response_generator.generate("tem sim, o Thor, um cachorro", llm_provider=llm)
    )

    assert str(reply) == "Thor! Que nome de herói! Ele late muito?", reply
    assert "PERGUNTA QUE VOCÊ FEZ" in systems(llm.messages)
    assert curiosity_manager.pending is None
    assert curiosity_manager.last_outcome == "learned"

    learned = [
        row
        for row in memory_manager.get_recent_memories(limit=20)
        if row["category"] == "learned"
    ]
    assert [row["content"] for row in learned] == [
        "O cachorro da casa se chama Thor."
    ], [dict(row) for row in learned]
    assert learned[0]["person_id"] is None

    # A tag não foi para o histórico.
    assert "aprendi" not in str(conversation_manager.get_history())

    # Turno seguinte: o aprendizado relevante volta via FTS (e só ele).
    memory_manager.save_memory("learned", "a cor favorita do Gabriel é verde", 4)
    llm2 = Mock("[curioso] Hmm, o Thor gosta de passear?")
    asyncio.run(
        response_generator.generate(
            "vamos levar o cachorro pra passear?", llm_provider=llm2
        )
    )
    text = systems(llm2.messages)
    assert "O QUE VOCÊ JÁ APRENDEU" in text and "Thor" in text, text
    assert "verde" not in text
    assert "PERGUNTA QUE VOCÊ FEZ" not in text

    # Injeção geral desligada por config; ligada, usa o FTS (sem os
    # aprendizados, que têm bloco próprio).
    memory_manager.save_memory("explicit", "o Gabriel prefere respostas curtas", 4)
    # (O settings liga as duas na F4 R2; aqui o caminho desligado.)
    config.data["memory"]["retrieval_enabled"] = False
    config.data["memory"]["extraction_enabled"] = False
    assert "MEMÓRIAS RELEVANTES" not in systems(
        response_generator.build_messages("me dá respostas curtas")
    )

    config.data["memory"]["retrieval_enabled"] = True
    try:
        text = systems(response_generator.build_messages("me dá respostas curtas"))
        assert "MEMÓRIAS RELEVANTES" in text and "respostas curtas" in text, text
    finally:
        config.data["memory"]["retrieval_enabled"] = False

    # [lembrar] só vale com a extração ligada (desligada por padrão).
    before = len(memory_manager.get_recent_memories(limit=50))
    memory_manager.handle_tags([("lembrar", "o Gabriel gosta de tênis")])
    assert len(memory_manager.get_recent_memories(limit=50)) == before
    assert memory_manager.extraction_rule() == ""

    conversation_manager.clear()
    memory_manager.clear_user_memory()


def main():

    tests = [
        test_data_tags,
        test_migration_idempotent,
        test_memory_filter_structural,
        test_catalog_and_one_at_a_time,
        test_decline_ignore_and_limits,
        test_catalog_sync,
        test_generator,
        test_behavior_engine_asks,
        test_response_generator_learns,
    ]

    for test in tests:
        test()
        print(f"[TEST] {test.__name__} ok")

    print(f"[TEST] Curiosidade e memória validadas ({len(tests)} casos).")


if __name__ == "__main__":
    main()
