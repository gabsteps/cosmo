"""
F4 R2: memória por pessoa ligada, intimidade por pessoa (com o jeito
dele variando), cumprimento pelo nome, curiosidade por pessoa, aviso do
cadastro com validade de 10 min e a WebUI Pessoas com memórias.

Sem câmera, sem som e sem rede (banco temporário do run_tests.sh e
bancos SQLite próprios).

Rodar a partir do diretório pai do pacote:
    python -m cosmo.tests.test_people_r2
"""

import asyncio
import random
import sqlite3
import tempfile
import threading

from datetime import datetime, timedelta
from pathlib import Path

from cosmo.core.config.settings_manager import config

from cosmo.data.database.repositories.person_repository import (
    PersonRepository,
    person_repository,
)

from cosmo.data.database.repositories.memory_repository import (
    memory_repository,
)

from cosmo.cognition.memory.memory_manager import memory_manager

from cosmo.cognition.people.intimacy import (
    BAND_CLOSE,
    BAND_FRIEND,
    BAND_KNOWN,
    BAND_UNKNOWN,
    Intimacy,
)


TMP = Path(tempfile.mkdtemp(prefix="cosmo_r2_"))


class TestDB:
    def __init__(self, name):

        self.lock = threading.Lock()
        self.connection = sqlite3.connect(TMP / name, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row

    def execute(self, query, params=()):

        with self.lock:
            cursor = self.connection.execute(query, params)
            self.connection.commit()
            return cursor

    def fetchone(self, query, params=()):

        with self.lock:
            return self.connection.execute(query, params).fetchone()

    def fetchall(self, query, params=()):

        with self.lock:
            return self.connection.execute(query, params).fetchall()


class Clock:
    def __init__(self, t=1_800_000_000.0):

        self.t = t

    def __call__(self):

        return self.t


def memory_on():

    config.data["memory"]["retrieval_enabled"] = True
    config.data["memory"]["extraction_enabled"] = True


# =========================
# 1. MEMÓRIA POR PESSOA
# =========================


def test_memory_per_person():

    memory_on()

    for pid in (None, 901, 902):
        memory_repository.delete_scoped(pid)

    save = memory_manager.save_memory

    assert save("explicit", "O cachorro Thor adora bolinha azul", 4, person_id=901)
    assert save("explicit", "O peixe Nemo vive no aquário azul", 4, person_id=902)
    assert save("explicit", "A casa tem um quintal com bolinha azul", 3)

    # Mesma frase para duas pessoas: as duas guardam (dedup por pessoa).
    assert save("explicit", "Gosta muito de pizza de calabresa", person_id=901)
    assert save("explicit", "Gosta muito de pizza de calabresa", person_id=902)
    assert save("explicit", "Gosta muito de pizza de calabresa", person_id=901) is None

    context = memory_manager.build_memory_context("e a bolinha azul?", person_id=901)
    assert "Thor" in context and "quintal" in context, context
    assert "Nemo" not in context, context

    # Ninguém reconhecido: só as globais.
    context = memory_manager.build_memory_context("e o aquário azul?")
    assert "Nemo" not in context and "Thor" not in context, context

    # "Lembra que X": gravado direto, da pessoa, com o nome.
    memory_id = memory_manager.remember_request(
        "Oi Cosmo. Lembra que eu tenho prova de matemática na sexta!",
        person_id=901,
        name="Gabriel",
    )
    row = memory_repository.get(memory_id)
    assert row["person_id"] == 901 and row["category"] == "explicit"
    assert (
        row["content"]
        == "Gabriel pediu para lembrar: eu tenho prova de matemática na sexta."
    ), row["content"]

    for text in ("lembra de mim?", "você lembra do que eu falei?", "Lembra?"):
        assert memory_manager.remember_request(text, person_id=901) is None, text

    # Pedido explícito volta no prompt mesmo sem palavra em comum.
    context = memory_manager.build_memory_context("o que eu faço hoje?", person_id=901)
    assert "prova de matemática" in context, context
    assert "prova" not in memory_manager.build_memory_context(
        "o que eu faço hoje?", person_id=902
    )

    # "Lembra que" que é pergunta ou lembrança compartilhada: nada.
    for text in (
        "lembra que a gente foi no parque ontem",
        "Lembra que eu fui no médico?",
        "lembra quando fomos ao cinema",
        "lembra que você prometeu",
        "lembra que aquele dia foi legal",
    ):
        assert memory_manager.remember_request(text, person_id=901) is None, text

    for text, expected in (
        ("Lembre-se de que a Mel é a minha gata", "a Mel é a minha gata"),
        ("não esquece que amanhã tem dentista", "amanhã tem dentista"),
        ("anota aí que a reunião é às 3", "a reunião é às 3"),
    ):
        mid = memory_manager.remember_request(text, person_id=901)
        assert (
            mid and expected.lower() in memory_repository.get(mid)["content"].lower()
        ), text

    # Sem pessoa (None) o "esquece tudo" não apaga nada, nem as globais.
    globals_before = len(memory_repository.scoped_memories(None))
    assert memory_manager.clear_all_memories(None) == 0
    assert len(memory_repository.scoped_memories(None)) == globals_before

    # "Esquece tudo sobre mim": só as da pessoa.
    assert memory_manager.clear_all_memories(901) >= 3
    assert memory_repository.scoped_memories(901) == []
    assert len(memory_repository.scoped_memories(902)) == 2
    assert len(memory_repository.scoped_memories(None)) >= 1

    for pid in (None, 902):
        memory_repository.delete_scoped(pid)

    print(
        "memória: por pessoa + globais, nunca de outra; 'lembra que' grava direto; esquecer só a sua: ok"
    )


class MockLLM:
    def __init__(self, text):

        self.text = text
        self.messages = None

    async def generate(self, messages):

        self.messages = messages

        return self.text


def systems(messages):
    """Mensagens de sistema da memória (sem o prompt: o "Evite repetir"
    tem as falas recentes dele)."""

    return "\n".join(m["content"] for m in messages[1:] if m["role"] == "system")


def test_response_generator_per_person():

    from cosmo.cognition.response.response_generator import response_generator
    from cosmo.cognition.conversation.conversation_manager import conversation_manager
    from cosmo.cognition.people.intimacy import intimacy

    memory_on()
    conversation_manager.clear()

    gabriel = person_repository.create("Gabriel")
    ana = person_repository.create("Ana")

    memory_manager.save_memory(
        "explicit", "Gabriel tem um cachorro chamado Thor", 4, person_id=gabriel
    )
    memory_manager.save_memory(
        "explicit", "Ana tem um cachorro chamado Rex", 4, person_id=ana
    )

    current = {"value": None}
    original = response_generator._person
    response_generator._person = lambda: current["value"]

    try:
        # Gabriel, intimidade alta (próximo): memórias dele, linha e jeito.
        person_repository.set_intimacy(gabriel, 80, "2026-12-07", 0, None)
        current["value"] = {
            "person_id": gabriel,
            "name": "Gabriel",
            "provisional": False,
            "confidence": "certo",
        }

        llm = MockLLM(
            "[feliz] Oi! O Thor tá bem?\n[lembrar: o Gabriel tem prova na sexta]"
        )
        asyncio.run(
            response_generator.generate(
                "Cosmo, lembra que eu tenho prova na sexta. E o cachorro?",
                llm_provider=llm,
            )
        )

        text = systems(llm.messages)
        prompt = llm.messages[0]["content"]
        assert "Thor" in text and "Rex" not in text, text
        assert "Com Gabriel você é bem à vontade (amigo próximo)" in prompt, prompt

        explicit = [
            row
            for row in memory_repository.scoped_memories(gabriel)
            if row["category"] == "explicit"
        ]
        # O pedido foi gravado direto e a marcação do LLM ignorada (sem
        # duplicar).
        assert sum("prova" in row["content"] for row in explicit) == 1, [
            r["content"] for r in explicit
        ]
        assert any(
            r["content"].startswith("Gabriel pediu para lembrar") for r in explicit
        )

        # Ana, desconhecida: memórias dela e o jeito tímido/educado.
        current["value"] = {
            "person_id": ana,
            "name": "Ana",
            "provisional": False,
            "confidence": "certo",
        }
        llm2 = MockLLM("[neutro] Oi, Ana.")
        asyncio.run(response_generator.generate("e o cachorro?", llm_provider=llm2))

        text = systems(llm2.messages)
        prompt = llm2.messages[0]["content"]
        assert "Rex" in text and "Thor" not in text, text
        assert "Você ainda não conhece Ana direito" in prompt, prompt
        assert "educadinho" in prompt, prompt

        # Ninguém reconhecido: sem linha de intimidade e sem memória de ninguém.
        current["value"] = None
        llm3 = MockLLM("[neutro] Oi!")
        asyncio.run(response_generator.generate("e o cachorro?", llm_provider=llm3))
        assert "Thor" not in systems(llm3.messages) and "Rex" not in systems(
            llm3.messages
        )
        assert "amigo próximo" not in llm3.messages[0]["content"]

    finally:
        response_generator._person = original

        for pid in (gabriel, ana):
            memory_repository.delete_scoped(pid)
            person_repository.delete(pid)

    print(
        "conversa: memórias e jeito de quem está na frente; 'lembra que' sem duplicar a marcação: ok"
    )


def test_forget_command_needs_confirmed_person():

    import cosmo.core.commands.local_command_handler as handler_module
    from cosmo.core.commands.local_command_handler import local_command_handler

    memory_on()
    memory_manager.save_memory("explicit", "A casa tem um gato chamado Bolinha", 3)
    memory_manager.save_memory(
        "explicit", "Gabriel joga futebol na quarta", 4, person_id=903
    )
    memory_manager.save_memory(
        "explicit", "Ana faz natação no sábado", 4, person_id=904
    )

    original = handler_module._current_person_id

    try:
        # Ninguém confirmado ("acho" ou rosto sumido): pergunta quem é.
        handler_module._current_person_id = lambda: None
        reply = local_command_handler.handle("memory_clear")
        assert reply == handler_module.FORGET_WHO
        assert len(memory_repository.scoped_memories(None)) >= 1
        assert len(memory_repository.scoped_memories(903)) == 1

        # Gabriel confirmado: só as dele.
        handler_module._current_person_id = lambda: 903
        reply = local_command_handler.handle("memory_clear")
        assert "esqueci" in reply, reply
        assert memory_repository.scoped_memories(903) == []
        assert len(memory_repository.scoped_memories(904)) == 1
        assert len(memory_repository.scoped_memories(None)) >= 1

    finally:
        handler_module._current_person_id = original
        memory_repository.delete_scoped(904)
        memory_manager.clear_user_memory()

    print(
        "'esquece tudo sobre mim': sem pessoa confirmada pergunta quem é; com pessoa, só as dela: ok"
    )


def test_confirmed_person():

    from cosmo.tests.test_face_recognition import make, feed, random_unit, near

    identity, repo, clock, _ = make()
    base = random_unit()
    pid = repo.create("Gabriel", now=clock.t)
    repo.add_embeddings(pid, [base, near(base, 0.95), near(base, 0.94)])

    # "acho que é": current existe, confirmada não.
    feed(identity, clock, near(base, 0.36), times=2)
    assert identity.current_person()["confidence"] == "acho"
    assert identity.confirmed_person() is None

    # "certo" com rosto visto agora: confirmada.
    feed(identity, clock, near(base, 0.7), times=2)
    assert identity.confirmed_person()["person_id"] == pid
    assert identity.confirmed_person_id() == pid

    # Rosto sumiu há mais de 30 s: continua current, mas não confirmada.
    clock.t += 31
    assert identity.current_person() is not None
    assert identity.confirmed_person() is None

    print(
        "pessoa confirmada: 'certo' + rosto nos últimos 30 s; 'acho' e rosto sumido não: ok"
    )


# =========================
# 2. INTIMIDADE
# =========================


def make_intimacy(cfg=None):

    db = TestDB(f"intimacy_{random.random()}.db")
    repo = PersonRepository(database=db)
    clock = Clock()
    settings = {
        "intimacy_enabled": True,
        "session_points": 1.0,
        "turn_points": 0.4,
        "max_turns": 6,
        "minute_points": 0.3,
        "max_minutes": 10,
        "memory_points": 1.0,
        "learned_points": 1.5,
        "daily_cap": 5.0,
        "decay_after_days": 14,
        "decay_per_day": 0.3,
        "bands": [15, 40, 70],
    }
    settings.update(cfg or {})

    return Intimacy(repo=repo, cfg=settings, clock=clock), repo, clock


def test_intimacy():

    intimacy, repo, clock = make_intimacy()
    pid = repo.create("Gabriel")

    # Conversa de 4 turnos e 3 min: 1 + 0,4*4 + 0,3*3 = 3,5.
    for _ in range(4):
        intimacy.note_turn(pid, session_id="s1")
    intimacy.on_session_ended({"session_id": "s1", "duration_seconds": 180}, [])
    assert abs(intimacy.value(pid) - 3.5) < 0.01, intimacy.value(pid)

    # Teto do dia (5): memória e aprendizado só completam até 5.
    intimacy.on_memory(pid, "explicit")
    intimacy.on_memory(pid, "learned")
    assert abs(intimacy.value(pid) - 5.0) < 0.01, intimacy.value(pid)

    # Dia seguinte: volta a subir.
    clock.t += 86400
    intimacy.on_memory(pid, "learned")
    assert abs(intimacy.value(pid) - 6.5) < 0.01

    # Sessão sem ninguém reconhecido: nada.
    intimacy.on_session_ended({"session_id": "s2", "duration_seconds": 60}, [])

    # Faixas.
    assert intimacy.band(10) == BAND_UNKNOWN and intimacy.band(15) == BAND_KNOWN
    assert intimacy.band(40) == BAND_FRIEND and intimacy.band(70) == BAND_CLOSE

    # Ausência longa: cai devagar (0,3/dia depois de 14 dias).
    repo.set_intimacy(pid, 50.0, "x", 0, clock.t)
    clock.t += 24 * 86400
    assert abs(intimacy.value(pid) - 47.0) < 0.01, intimacy.value(pid)
    assert intimacy.band(intimacy.value(pid)) == BAND_FRIEND

    # Perfil: offsets e linha por faixa; visitante sem nome.
    profile = intimacy.profile({"person_id": pid})
    assert profile["band"] == BAND_FRIEND and "é seu amigo" in profile["line"]
    assert profile["offsets"]["formality"] < 0

    visitor = repo.create("visitante 1", provisional=True)
    profile = intimacy.profile({"person_id": visitor})
    assert profile["band"] == BAND_UNKNOWN and "não sabe o nome" in profile["line"]
    assert profile["offsets"]["formality"] > 0 and profile["offsets"]["sarcasm"] < 0
    assert intimacy.profile(None) is None

    # Visitante também acumula.
    intimacy.note_turn(visitor, session_id="s3")
    intimacy.on_session_ended({"session_id": "s3", "duration_seconds": 30}, [])
    assert intimacy.value(visitor) > 0

    print(
        "intimidade: sessão/turnos/minutos/memória, teto do dia, queda lenta, faixas e perfil: ok"
    )


def test_intimacy_seed_and_race():

    db = TestDB("seed.db")

    # Banco da R1: persons sem as colunas da intimidade.
    db.execute(
        """
        CREATE TABLE persons (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            provisional INTEGER NOT NULL DEFAULT 0, created_at REAL,
            updated_at REAL, last_seen REAL,
            sightings INTEGER NOT NULL DEFAULT 0, asked_at REAL,
            ask_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    db.execute("INSERT INTO persons(name, provisional) VALUES('Gabriel', 0)")
    db.execute("INSERT INTO persons(name, provisional) VALUES('visitante 1', 1)")

    # A semente vem de people.seed_named_intimacy (0 no settings.yaml
    # desde 2026-12-07); o teste fixa 55 para ver a semeadura.
    from cosmo.core.config.settings_manager import config as _config

    people_cfg = _config.data.setdefault("people", {})
    old_seed = people_cfg.get("seed_named_intimacy")
    people_cfg["seed_named_intimacy"] = 55
    try:
        repo = PersonRepository(database=db)
        repo.ensure_schema()
    finally:
        people_cfg["seed_named_intimacy"] = old_seed

    rows = {
        r["name"]: r["intimacy"]
        for r in db.fetchall("SELECT name, intimacy FROM persons")
    }
    assert rows == {"Gabriel": 55.0, "visitante 1": 0.0}, rows

    # Só quando a coluna nasce: outra instância não semeia de novo.
    db.execute("UPDATE persons SET intimacy = 10 WHERE name = 'Gabriel'")
    PersonRepository(database=db).ensure_schema()
    assert (
        db.fetchone("SELECT intimacy FROM persons WHERE name = 'Gabriel'")["intimacy"]
        == 10
    )

    # Corrida: a lista de colunas lida antes de outra thread criar.
    class Stale(TestDB):
        def __init__(self, inner):
            self.inner = inner

        def execute(self, query, params=()):
            return self.inner.execute(query, params)

        def fetchone(self, query, params=()):
            return self.inner.fetchone(query, params)

        def fetchall(self, query, params=()):
            if "table_info(persons)" in query:
                return [{"name": "id"}, {"name": "name"}]
            return self.inner.fetchall(query, params)

    PersonRepository(database=Stale(db)).ensure_schema()  # sem exceção
    assert (
        db.fetchone("SELECT intimacy FROM persons WHERE name = 'Gabriel'")["intimacy"]
        == 10
    )

    print(
        "intimidade inicial: nomeados 55 (configurável) só na migração, visitantes 0, corrida tolerada: ok"
    )


def test_prompt_offsets():

    from cosmo.cognition.personality.prompt_builder import PromptBuilder
    from cosmo.cognition.response.response_generator import response_generator

    builder = PromptBuilder()
    persona = response_generator.persona

    plain = builder.build_system_prompt(persona)
    close = builder.build_system_prompt(
        persona,
        offsets={"formality": -25, "humor": 15, "sarcasm": 15},
        person_line="Com Gabriel você é bem à vontade (amigo próximo): brinca e provoca de leve.",
    )
    shy = builder.build_system_prompt(
        persona,
        offsets={"formality": 25, "sarcasm": -25, "confidence": -15},
        person_line="Você ainda não conhece Ana direito: fica mais tímido e educadinho.",
    )

    assert "amigo próximo" in close and "amigo próximo" not in plain
    style_close = next(l for l in close.splitlines() if l.startswith("Seu jeito agora"))
    style_shy = next(l for l in shy.splitlines() if l.startswith("Seu jeito agora"))
    assert style_close != style_shy, (style_close, style_shy)
    assert "educadinho" in style_shy or "sem ironia" in style_shy, style_shy

    # A personalidade global não mudou.
    assert (
        builder.build_system_prompt(persona).splitlines()[:-1]
        == plain.splitlines()[:-1]
    )

    print(
        f"prompt: jeito com o próximo [{style_close[:90]}] x desconhecido [{style_shy[:90]}]: ok"
    )


# =========================
# 3. CUMPRIMENTO PELO NOME
# =========================


def test_greeting_by_name():

    from cosmo.cognition.behavior.catalog import load_catalog
    from cosmo.tests.test_behavior_engine import make_engine, tick

    catalog = [
        b for b in load_catalog() if b.id in ("cumprimentar_nome", "cumprimentar")
    ]
    assert len(catalog) == 2

    class People:
        def __init__(self, person):
            self.person = person
            self.greeted = []
            self.cooldown = False

        def greet_candidate(self, now=None, anyone=False):
            if self.person is None:
                return None
            if anyone:
                return self.person
            return None if self.cooldown else self.person

        def mark_greeted(self, person_id, now=None):
            self.greeted.append(person_id)

        def ask_candidate(self, now=None):
            return None

    def arrive(engine, clock, seconds=0):
        asyncio.run(engine.on_person_left({"at": clock.t}))
        clock.advance(15 * 60)
        asyncio.run(engine.on_person_appeared({"at": clock.t, "face_count": 1}))
        clock.advance(seconds)

    spoken = {}

    for key, expected in (
        ("proximo", "Gabriel"),
        ("amigo", "Gabriel"),
        ("desconhecido", "Gabriel"),
        ("visitante", "de novo"),
    ):
        engine, clock = make_engine(hour=15, catalog=catalog)
        people = People({"id": 3, "name": "Gabriel", "key": key})
        engine._people = people
        arrive(engine, clock)
        result = tick(engine)
        assert result is not None and result.id == "cumprimentar_nome", (key, result)
        text = engine._speaker.calls[-1][1]
        assert expected in text, (key, text)
        assert people.greeted == [3]
        spoken[key] = text

    # Reconhecido, mas no cooldown por pessoa: ninguém cumprimenta.
    engine, clock = make_engine(hour=15, catalog=catalog)
    people = People({"id": 3, "name": "Gabriel", "key": "amigo"})
    people.cooldown = True
    engine._people = people
    arrive(engine, clock, seconds=10)
    assert tick(engine) is None

    # Ninguém reconhecido: o cumprimento genérico, só depois de 6 s.
    engine, clock = make_engine(hour=15, catalog=catalog)
    engine._people = People(None)
    arrive(engine, clock)
    assert tick(engine) is None
    clock.advance(6)
    assert tick(engine).id == "cumprimentar"

    # Silêncio noturno respeitado.
    engine, clock = make_engine(hour=23, catalog=catalog)
    engine._people = People({"id": 3, "name": "Gabriel", "key": "proximo"})
    arrive(engine, clock)
    assert tick(engine) is None and engine.last_block == "quiet_hours"

    print(
        f"cumprimento: pelo nome e pela intimidade {spoken}, cooldown por pessoa, genérico sem ninguém: ok"
    )


def test_greet_candidate_real():

    from cosmo.cognition.people.introductions import Introductions

    db = TestDB("greet.db")
    repo = PersonRepository(database=db)
    clock = Clock()
    pid = repo.create("Gabriel", now=clock.t)
    repo.set_intimacy(pid, 45.0, "x", 0, clock.t)
    visitor = repo.create("visitante 1", provisional=True, now=clock.t)

    class Ident:
        enabled = True
        current = None
        fresh = True

        def current_person(self):
            return dict(self.current) if self.current else None

        def confirmed_person(self):
            current = self.current
            if not current or current["confidence"] != "certo" or not self.fresh:
                return None
            return dict(current)

    ident = Ident()
    intro = Introductions(
        identity=ident, repo=repo, cfg={}, clock=clock, vision_running=lambda: True
    )

    assert intro.greet_candidate() is None

    ident.current = {
        "person_id": pid,
        "name": "Gabriel",
        "provisional": False,
        "confidence": "acho",
    }
    assert intro.greet_candidate() is None  # só com certeza
    assert intro.greet_candidate(anyone=True)["id"] == pid

    ident.current["confidence"] = "certo"
    ident.fresh = False
    assert intro.greet_candidate() is None  # rosto sumido
    ident.fresh = True
    item = intro.greet_candidate()
    assert item == {"id": pid, "name": "Gabriel", "key": "amigo"}, item

    intro.mark_greeted(pid)
    assert intro.greet_candidate() is None
    clock.t += 3 * 3600 + 1
    assert intro.greet_candidate() is not None

    ident.current = {
        "person_id": visitor,
        "name": "visitante 1",
        "provisional": True,
        "confidence": "certo",
    }
    assert intro.greet_candidate()["key"] == "visitante"

    print(
        "cumprimento: candidato com certeza, faixa da intimidade, cooldown de 3 h, visitante: ok"
    )


# =========================
# 4. CURIOSIDADE POR PESSOA
# =========================


def test_curiosity_per_person():

    from cosmo.data.database.repositories.curiosity_repository import (
        CuriosityRepository,
    )
    from cosmo.cognition.curiosity.curiosity_manager import CuriosityManager

    catalog = TMP / "cur.yaml"
    catalog.write_text(
        "curiosities:\n"
        '  - {key: p_cor, kind: pessoa, question: "Qual é a sua cor favorita?"}\n',
        encoding="utf-8",
    )

    class Memory:
        def __init__(self):
            self.saved = []

        def save_memory(self, category, content, importance=3, person_id=None, **kw):
            self.saved.append((content, person_id))
            return len(self.saved)

    clock = Clock()
    who = {"id": None}
    memory = Memory()
    manager = CuriosityManager(
        cfg={
            "enabled": True,
            "interval_minutes": [30, 60],
            "max_attempts": 3,
            "answer_window_seconds": 180,
            "retry_days": {"ignored": 3, "declined": 14, "unclear": 2},
            "decline_cooldown_minutes": 240,
            "ignored_cooldown_minutes": 90,
        },
        repository=CuriosityRepository(TestDB("cur.db")),
        clock=clock,
        rng=random.Random(1),
        catalog_path=catalog,
        memory=memory,
        person_getter=lambda: who["id"],
    )

    # Ninguém reconhecido: pergunta de pessoa não sai.
    assert manager.next_question() is None

    # Gabriel (3): pergunta, aprende, memória dele.
    who["id"] = 3
    item = manager.next_question()
    assert (
        item
        and item["key"] == "p_cor"
        and item["person_id"] == 3
        and item["per_person"]
    )
    manager.mark_asked(item, item["question"])
    assert manager.on_learned("a cor favorita dele é verde")
    assert memory.saved == [("a cor favorita dele é verde", 3)]

    # Ana (4): a mesma pergunta pode ser feita a ela...
    clock.t += 2 * 3600
    who["id"] = 4
    item = manager.next_question()
    assert item and item["key"] == "p_cor" and item["person_id"] == 4
    manager.mark_asked(item, item["question"])
    manager.on_declined()

    # ...mas não de novo ao Gabriel.
    clock.t += 300 * 60
    who["id"] = 3
    assert manager.next_question() is None

    # Pergunta só para o Gabriel (gerada para ele).
    assert manager.add_item(
        "llm_x", "pessoa", "Como foi a prova de matemática?", person_id=3, source="llm"
    )
    item = manager.next_question()
    assert item and item["key"] == "llm_x" and item["person_id"] == 3
    who["id"] = 4
    clock.t += 15 * 86400
    assert manager.next_question()["key"] == "p_cor"  # a da Ana voltou (recusa expirou)

    # Apagar a pessoa leva o andamento dela; juntar move sem duplicar.
    preg = PersonRepository(database=manager.repo.db)
    preg.ensure_schema()
    for pid in (3, 4):
        manager.repo.db.execute(
            "INSERT OR IGNORE INTO persons(id, name, provisional) VALUES(?, ?, 0)",
            (pid, f"p{pid}"),
        )
    preg.merge_into(4, 3)
    rows = manager.repo.db.fetchall("SELECT * FROM curiosity_person")
    assert [r["person_id"] for r in rows] == [3], [dict(r) for r in rows]
    assert rows[0]["status"] == "learned"  # o de 3 (aprendido) ficou
    preg.delete(3)
    assert manager.repo.db.fetchall("SELECT * FROM curiosity_person") == []

    # Gerador das 4h: pergunta para uma pessoa específica.
    from cosmo.cognition.curiosity.curiosity_generator import (
        CuriosityGenerator,
        parse_questions,
        parse_questions_full,
    )

    text = (
        '[{"kind": "pessoa", "question": "Que matéria você mais gosta?", "pessoa_id": 3},'
        ' {"kind": "casa", "question": "Quem rega as plantas?", "pessoa_id": 3},'
        ' {"kind": "pessoa", "question": "Qual seu doce preferido?", "pessoa_id": 99}]'
    )
    full = parse_questions_full(text)
    assert full[0][2] == 3 and full[1][2] is None
    assert parse_questions(text)[0] == ("pessoa", "Que matéria você mais gosta?")

    async def llm(messages):
        assert "3: Gabriel" in messages[1]["content"]
        return text

    generator = CuriosityGenerator(
        manager=manager,
        cfg={"enabled": True, "hour": 0, "max_new": 3, "max_active": 40},
        clock=clock,
        llm=llm,
        reflection_day=lambda: None,
        sources=lambda: (["(Gabriel) gosta de verde"], ["tenho prova"]),
        persons=lambda: {3: "Gabriel"},
    )
    added = asyncio.run(generator.generate())
    by_question = {item["question"]: item["person_id"] for item in added}
    assert by_question["Que matéria você mais gosta?"] == 3
    assert by_question["Qual seu doce preferido?"] is None  # id 99 não existe
    assert by_question["Quem rega as plantas?"] is None

    print(
        "curiosidade: por pessoa (mesma pergunta para outra, nunca de novo à mesma), gerada para alguém: ok"
    )


def test_curiosity_migration_seed():

    from cosmo.data.database.repositories.curiosity_repository import (
        CuriosityRepository,
    )

    db = TestDB("cur_mig.db")
    db.execute(
        "CREATE TABLE memories (id INTEGER PRIMARY KEY, content TEXT, person_id INTEGER)"
    )
    db.execute("INSERT INTO memories(id, content, person_id) VALUES(1, 'verde', 3)")
    db.execute("INSERT INTO memories(id, content, person_id) VALUES(2, 'pizza', NULL)")

    # Banco da F3.8: curiosities sem curiosity_person, duas já aprendidas.
    old = CuriosityRepository(db)
    old.ensure_table()
    db.execute("DROP TABLE curiosity_person")
    old.add("p_cor", "pessoa", "Qual é a sua cor favorita?")
    old.add("p_comida", "pessoa", "Qual é a sua comida favorita?")
    old.add("p_time", "pessoa", "Você torce pra algum time?")
    db.execute("UPDATE curiosities SET status='learned', memory_id=1 WHERE key='p_cor'")
    db.execute(
        "UPDATE curiosities SET status='learned', memory_id=2 WHERE key='p_comida'"
    )

    repo = CuriosityRepository(db)
    repo.ensure_table()

    seeded = db.fetchall("SELECT * FROM curiosity_person")
    assert [(r["person_id"], r["status"]) for r in seeded] == [(3, "learned")]

    # Aprendidas antes da migração não voltam (nem para outra pessoa).
    for pid in (3, 4):
        keys = [item["key"] for item in repo.askable(10**10, pid)]
        assert keys == ["p_time"], (pid, keys)

    print(
        "curiosidade: migração semeia as aprendidas com dono; sem dono não voltam: ok"
    )


# =========================
# 5. AVISO DO CADASTRO
# =========================


def test_announcer_waits_for_presence():

    from cosmo.cognition.people import announcer
    from cosmo.cognition.behavior.behavior_engine import behavior_engine
    from cosmo.core.runtime.runtime_state import runtime_state

    assert announcer.DEFAULT_WAIT_SECONDS == 600.0
    assert float(config.get("faces", "announce_wait_seconds")) == 600

    runtime_state.set_idle()
    previous = behavior_engine.present

    try:
        behavior_engine.present = False
        assert announcer._can_speak() is False

        behavior_engine.present = True
        assert announcer._can_speak() is True

    finally:
        behavior_engine.present = previous

    print("aviso do cadastro: vale 10 min e espera a pessoa estar presente: ok")


# =========================
# 6. WEBUI
# =========================


def test_webui_memories():

    from fastapi.testclient import TestClient
    from cosmo.interfaces.webui.webui_app import app

    client = TestClient(app)

    pid = person_repository.create("Gabriel")
    person_repository.set_intimacy(pid, 42.0, "x", 0, None)
    memory_manager.save_memory(
        "explicit", "Gabriel gosta de jogar xadrez", 4, person_id=pid
    )

    try:
        people = {p["id"]: p for p in client.get("/api/persons").json()["pessoas"]}
        person = people[pid]
        # 42 + 1 da memória guardada.
        assert person["intimidade"] == 43.0 and person["faixa"] == "amigo", person
        assert person["memorias"] == 1

        rows = client.get(f"/api/persons/{pid}/memories").json()
        assert len(rows) == 1 and "xadrez" in rows[0]["conteudo"]

        assert client.delete(f"/api/memories/{rows[0]['id']}").status_code == 200
        assert client.get(f"/api/persons/{pid}/memories").json() == []
        assert client.delete(f"/api/memories/{rows[0]['id']}").status_code == 404

        page = client.get("/pessoas").text
        assert "persons.js?v=20261207-r2" in page and "persons-memories" in page

    finally:
        person_repository.delete(pid)

    print("WebUI: intimidade, faixa, nº e lista de memórias, apagar memória: ok")


def main():

    test_memory_per_person()
    test_response_generator_per_person()
    test_forget_command_needs_confirmed_person()
    test_confirmed_person()
    test_intimacy()
    test_intimacy_seed_and_race()
    test_prompt_offsets()
    test_greeting_by_name()
    test_greet_candidate_real()
    test_curiosity_per_person()
    test_curiosity_migration_seed()
    test_announcer_waits_for_presence()
    test_webui_memories()

    print("test_people_r2: OK")


if __name__ == "__main__":
    main()
