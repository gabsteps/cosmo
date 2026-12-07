"""
F4.1: reconhecimento facial (YuNet + SFace), pessoas provisórias e
nomeadas, cadastro por voz, "quem é você?", correção, contexto do mundo
e a página Pessoas da WebUI.

Sem câmera e sem som. A lógica usa embeddings sintéticos e um banco
SQLite temporário; a parte com os modelos de verdade usa imagens de
exemplo do OpenCV em ~/staging/faces_test (pulada se não houver).

Rodar a partir do diretório pai do pacote:
    python -m cosmo.tests.test_face_recognition
"""

import asyncio
import random
import sqlite3
import tempfile
import threading
import time

from pathlib import Path

import numpy as np

from cosmo.core.events.event_types import (
    FACE_ENROLLMENT_FINISHED,
    PERSON_LEFT,
    PERSON_RECOGNIZED,
)

from cosmo.data.database.repositories.person_repository import (
    PersonRepository,
)

from cosmo.vision.recognition.identity import (
    FaceIdentity,
)

from cosmo.cognition.people.introductions import (
    Introductions,
    parse,
)

from cosmo.cognition.world.world_context import (
    WorldContext,
)


# =========================
# APOIO
# =========================


class TestDB:
    """Mesma interface do Database (execute/fetchone/fetchall)."""

    def __init__(self):

        self.lock = threading.Lock()
        self.path = Path(tempfile.mkdtemp(prefix="cosmo_faces_")) / "t.db"
        self.connection = sqlite3.connect(self.path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute(
            "CREATE TABLE memories (id INTEGER PRIMARY KEY, content TEXT, "
            "person_id INTEGER)"
        )
        self.connection.execute(
            "CREATE TABLE curiosities (id INTEGER PRIMARY KEY, question TEXT, "
            "person_id INTEGER)"
        )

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


RNG = np.random.default_rng(42)
DIM = 128


def unit(vector):

    vector = np.asarray(vector, dtype=np.float32)

    return vector / np.linalg.norm(vector)


def random_unit():

    return unit(RNG.normal(size=DIM))


def near(base, cos: float):
    """Vetor com cosseno ~cos em relação a base."""

    noise = RNG.normal(size=DIM).astype(np.float32)
    noise -= noise.dot(base) * base
    noise = unit(noise)

    return unit(cos * base + np.sqrt(max(1 - cos * cos, 0.0)) * noise)


class FakeEmbedder:
    """landmarks = o próprio vetor (o teste escolhe o embedding)."""

    ready = True

    def __init__(self, sharpness=100.0):

        self.sharpness = sharpness
        self.calls = 0

    def embed(self, frame, landmarks):

        self.calls += 1

        return np.asarray(landmarks, dtype=np.float32), self.sharpness


def detection(vector, width=120, confidence=0.95):

    return {
        "detection_ready": True,
        "skipped": False,
        "face_count": 1,
        "faces": [
            {
                "x": 100,
                "y": 80,
                "width": width,
                "height": width,
                "confidence": confidence,
                "landmarks": vector,
            }
        ],
    }


FRAME = np.zeros((480, 640, 3), dtype=np.uint8)

CFG = {
    "recognition_enabled": True,
    "min_face_px": 80,
    "recognize_fps": 1.0,
    "threshold": 0.42,
    "maybe_threshold": 0.30,
    "confirm_frames": 2,
    "match": "top3",
    "min_sharpness": 25.0,
    "min_detection_score": 0.85,
    "provisional_enabled": True,
    "provisional_min_samples": 4,
    "provisional_max_samples": 10,
    "max_provisional": 3,
    "sighting_gap_seconds": 600.0,
    "enroll_samples": 8,
    "enroll_min_samples": 5,
    "enroll_timeout_seconds": 30.0,
    "enroll_dedup_similarity": 0.95,
    "max_samples_per_person": 20,
    "seen_write_seconds": 30.0,
    "ask_name_enabled": True,
    "ask_min_sightings": 2,
    "ask_cooldown_hours": 6,
    "ask_max": 3,
    "answer_ttl_seconds": 60,
}


class Clock:
    def __init__(self, t=1_800_000_000.0):

        self.t = t

    def __call__(self):

        return self.t


def make(cfg=None):

    db = TestDB()
    repo = PersonRepository(database=db)
    clock = Clock()
    identity = FaceIdentity(
        repo=repo, embedder=FakeEmbedder(), cfg=dict(CFG, **(cfg or {})), clock=clock
    )

    return identity, repo, clock, db


def feed(identity, clock, vector, times=1, dt=1.0, **kwargs):

    events = []

    for _ in range(times):
        events.extend(identity.observe(FRAME, detection(vector, **kwargs)))
        clock.t += dt

    return events


def named(repo, name):
    """Pessoas com este nome (o nome não é chave: pode haver várias)."""

    return [p for p in repo.list() if p["name"] == name]


def finished(events):

    return [payload for name, payload in events if name == FACE_ENROLLMENT_FINISHED]


def recognized(events):

    return [payload for name, payload in events if name == PERSON_RECOGNIZED]


# =========================
# 1. BANCO
# =========================


def test_repository_schema_and_crud():

    db = TestDB()
    repo = PersonRepository(database=db)

    # Idempotente: duas instâncias, duas vezes.
    repo.ensure_schema()
    PersonRepository(database=db).ensure_schema()

    tables = {row["name"] for row in db.fetchall("SELECT name FROM sqlite_master")}
    assert {"persons", "face_embeddings"} <= tables, tables

    assert repo.next_visitor_name() == "visitante 1"
    v1 = repo.create("visitante 1", provisional=True, now=10)
    assert repo.next_visitor_name() == "visitante 2"

    base = random_unit()
    repo.add_embeddings(v1, [base, near(base, 0.8)], now=10)
    persons, ids, matrix = repo.gallery()
    assert matrix.shape == (2, DIM) and list(ids) == [v1, v1]
    assert abs(float(matrix[0] @ base) - 1.0) < 1e-5

    # Promover mantém o id.
    repo.rename(v1, "Gabriel", now=20)
    person = repo.get(v1)
    assert person["name"] == "Gabriel" and person["provisional"] == 0

    # Junção explícita: embeddings, memórias e curiosidades vão junto.
    v2 = repo.create("visitante 2", provisional=True, now=30)
    repo.add_embeddings(v2, [near(base, 0.7)], now=30)
    db.execute("INSERT INTO memories(content, person_id) VALUES('x', ?)", (v2,))
    db.execute("INSERT INTO curiosities(question, person_id) VALUES('q', ?)", (v2,))
    repo.merge_into(v2, v1)
    assert repo.get(v2) is None
    assert repo.count_embeddings(v1) == 3
    assert db.fetchone("SELECT person_id FROM memories")["person_id"] == v1
    assert db.fetchone("SELECT person_id FROM curiosities")["person_id"] == v1

    # Teto por pessoa: saem as mais antigas.
    repo.add_embeddings(v1, [random_unit() for _ in range(5)], max_per_person=4)
    assert repo.count_embeddings(v1) == 4

    # Provisórias além do limite: as vistas há mais tempo.
    old = [repo.create(f"visitante {n}", provisional=True, now=n) for n in (3, 4, 5)]
    assert repo.provisional_overflow(2) == [old[0]]

    # Apagar remove embeddings, memórias e curiosidades (nada órfão).
    repo.delete(v1)
    assert repo.get(v1) is None
    assert repo.count_embeddings(v1) == 0
    assert db.fetchone("SELECT COUNT(*) AS n FROM memories")["n"] == 0
    assert db.fetchone("SELECT COUNT(*) AS n FROM curiosities")["n"] == 0

    print(
        "banco: persons/face_embeddings idempotente, promover, juntar, teto, apagar: ok"
    )


# =========================
# 2. IDENTIDADE
# =========================


def test_unknown_recurring_becomes_visitor():

    identity, repo, clock, _ = make()
    face = random_unit()

    # Rosto pequeno (< 80 px): nem roda o SFace.
    assert feed(identity, clock, face, times=3, width=60) == []
    assert identity.embedder.calls == 0

    # Desconhecido: 2 iguais confirmam; com 4 amostras boas e coerentes
    # vira "visitante 1".
    events = feed(identity, clock, near(face, 0.9))
    events += feed(identity, clock, near(face, 0.9))
    assert recognized(events) == [] and identity.current is None
    events += feed(identity, clock, near(face, 0.9), times=3)
    got = recognized(events)
    assert len(got) == 1, got
    assert got[0]["name"] == "visitante 1" and got[0]["provisional"]
    assert got[0]["source"] == "novo_visitante"
    person_id = got[0]["person_id"]
    assert repo.count_embeddings(person_id) == 4

    # Depois reconhece pela galeria, sem evento repetido.
    events = feed(identity, clock, near(face, 0.85), times=3)
    assert recognized(events) == []
    assert identity.current_person_id() == person_id

    # Amostras ruins (borradas) não criam visitante.
    other, repo2, clock2, _ = make()
    other._embedder = FakeEmbedder(sharpness=5.0)
    feed(other, clock2, random_unit(), times=8)
    assert repo2.list() == []

    # Rostos diferentes a cada frame (sem coerência) também não.
    third, repo3, clock3, _ = make()
    for _ in range(8):
        feed(third, clock3, random_unit())
    assert repo3.list() == [], repo3.list()

    print(
        "visitante: rosto recorrente coerente vira 'visitante 1'; borrado/misturado não: ok"
    )


def test_thresholds_confirmation_and_rate():

    identity, repo, clock, _ = make()
    base = random_unit()
    pid = repo.create("Gabriel", now=clock.t)
    repo.add_embeddings(pid, [base, near(base, 0.95), near(base, 0.93)])

    # >= 0,42 em 2 frames seguidos: certo.
    probe = near(base, 0.6)
    events = feed(identity, clock, probe)
    assert recognized(events) == []
    events = feed(identity, clock, probe)
    got = recognized(events)
    assert got and got[0]["name"] == "Gabriel" and got[0]["confidence"] == "certo", got

    # Taxa: 2 frames no mesmo segundo -> SFace roda uma vez só.
    calls = identity.embedder.calls
    identity.observe(FRAME, detection(probe))
    identity.observe(FRAME, detection(probe))
    assert identity.embedder.calls == calls + 1

    # 0,30-0,42: "acho que é"; sobe para certo depois, com evento.
    identity2, repo2, clock2, _ = make()
    pid2 = repo2.create("Ana", now=clock2.t)
    repo2.add_embeddings(pid2, [base, near(base, 0.97), near(base, 0.96)])
    events = feed(identity2, clock2, near(base, 0.36), times=2)
    got = recognized(events)
    assert got and got[0]["confidence"] == "acho", got
    events = feed(identity2, clock2, near(base, 0.7), times=2)
    got = recognized(events)
    assert got and got[0]["confidence"] == "certo", got

    # Abaixo de 0,30: desconhecido (tira quem estava).
    feed(identity2, clock2, near(base, 0.1), times=2)
    assert identity2.current is None

    # top3 x max: com top3, um único embedding parecido não basta.
    identity3, repo3, clock3, _ = make()
    pid3 = repo3.create("Leo", now=clock3.t)
    lone = random_unit()
    repo3.add_embeddings(pid3, [lone, random_unit(), random_unit()])
    person, score, level = identity3.match(near(lone, 0.6))
    assert level is None and score < 0.30, (score, level)
    identity3.cfg["match"] = "max"
    person, score, level = identity3.match(near(lone, 0.6))
    assert person == pid3 and level == "certo", (score, level)

    # Reset (pessoa saiu): ninguém na frente.
    identity.reset("teste")
    assert identity.current_person() is None

    print(
        "limiares: certo >= 0,42, 'acho' 0,30-0,42, 2 frames, 1/s, top3 x max, reset: ok"
    )


def test_sightings_and_seen():

    identity, repo, clock, _ = make()
    base = random_unit()
    pid = repo.create("Gabriel", now=clock.t)
    repo.add_embeddings(pid, [base, near(base, 0.95), near(base, 0.94)])

    feed(identity, clock, near(base, 0.8), times=2)
    assert repo.get(pid)["sightings"] == 1  # mesma aparição da criação

    identity.reset("saiu")
    clock.t += 3600
    feed(identity, clock, near(base, 0.8), times=2)
    person = repo.get(pid)
    assert person["sightings"] == 2 and person["last_seen"] >= clock.t - 2

    print("aparições: voltar depois de 10 min conta outra aparição: ok")


def test_enrollment():

    identity, repo, clock, _ = make()
    face = random_unit()

    identity.start_enrollment("Gabriel", now=clock.t)

    # Mesma pose não acrescenta; outro rosto também não.
    feed(identity, clock, face, dt=0.5)
    feed(identity, clock, face, dt=0.5)
    feed(identity, clock, random_unit(), dt=0.5)
    assert len(identity.enrollment["samples"]) == 1

    events = []
    for _ in range(7):
        events += feed(identity, clock, near(face, 0.8), dt=0.5)

    got = recognized(events)
    assert got and got[0]["name"] == "Gabriel" and got[0]["source"] == "cadastro", got
    pid = got[0]["person_id"]
    assert repo.count_embeddings(pid) == 8
    assert identity.enrollment is None
    assert identity.last_enrollment["status"] == "ok"
    assert identity.current_person()["name"] == "Gabriel"
    done = finished(events)
    assert len(done) == 1 and done[0]["status"] == "ok", done
    assert done[0]["name"] == "Gabriel" and done[0]["samples"] == 8
    assert done[0]["person_id"] == pid and not done[0]["known"]

    # Prazo: com menos de 5 amostras, nada é gravado.
    identity.start_enrollment("Pedro", now=clock.t)
    feed(identity, clock, random_unit(), dt=0.5)
    clock.t += 40
    events = identity.observe(FRAME, None)
    assert identity.enrollment is None
    assert identity.last_enrollment["status"] == "incompleto"
    done = finished(events)
    assert done and done[0]["status"] == "incompleto" and done[0]["name"] == "Pedro", (
        done
    )

    # Mais amostras de quem já era conhecido: known no resultado.
    identity.start_enrollment("Gabriel", person_id=pid, now=clock.t, known=True)
    events = []
    for _ in range(8):
        events += feed(identity, clock, near(face, 0.8), dt=0.5)
    done = finished(events)
    assert done and done[0]["status"] == "ok" and done[0]["known"], done
    assert named(repo, "Pedro") == []

    # Prazo com 5 amostras: grava.
    identity2, repo2, clock2, _ = make()
    other = random_unit()
    identity2.start_enrollment("Maria", now=clock2.t)
    for _ in range(5):
        feed(identity2, clock2, near(other, 0.8), dt=0.5)
    clock2.t += 40
    events = identity2.observe(FRAME, None)
    assert recognized(events)[0]["name"] == "Maria"
    assert repo2.count_embeddings(named(repo2, "Maria")[0]["id"]) == 5

    # Cadastro de quem já era provisória: promove (mesmo id).
    identity3, repo3, clock3, _ = make()
    visitor_face = random_unit()
    feed(identity3, clock3, near(visitor_face, 0.9), times=6)
    visitor = identity3.current_person()
    assert visitor and visitor["provisional"]
    identity3.reset("saiu")
    identity3.start_enrollment("Lucas", now=clock3.t)
    for _ in range(8):
        feed(identity3, clock3, near(visitor_face, 0.8), dt=0.5)
    lucas = named(repo3, "Lucas")
    assert len(lucas) == 1 and lucas[0]["id"] == visitor["person_id"], (lucas, visitor)
    assert len(repo3.list()) == 1

    print(
        "cadastro: 8 amostras diferentes, prazo (<5 nada, 5 grava), promove provisória: ok"
    )


def test_name_never_merges_and_forget():

    identity, repo, clock, db = make()
    face = random_unit()
    feed(identity, clock, near(face, 0.9), times=6)
    visitor = identity.current_person()

    # Nome novo: promove a provisória, mesmo id, evento com o nome.
    final = identity.name_person(visitor["person_id"], "Gabriel")
    assert final == visitor["person_id"]
    assert identity.current_person()["name"] == "Gabriel"
    assert not identity.current_person()["provisional"]
    events = identity.observe(FRAME, None)
    assert recognized(events)[0]["source"] == "nome"

    # Outra provisória com o MESMO nome: continua com o próprio id.
    other = random_unit()
    identity.reset("troca")
    feed(identity, clock, near(other, 0.9), times=6)
    second = identity.current_person()
    assert second["provisional"] and second["person_id"] != final
    before = repo.count_embeddings(final)
    kept = identity.name_person(second["person_id"], "gabriel")
    assert kept == second["person_id"] and repo.get(kept)["name"] == "gabriel"
    assert repo.get(final) is not None and repo.count_embeddings(final) == before
    assert len(repo.list()) == 2

    # Por voz, uma nomeada não é renomeada; pela WebUI é (e não junta).
    assert identity.name_person(final, "Pedro") == final
    assert repo.get(final)["name"] == "Gabriel"
    identity.rename(kept, "Gabriel")
    assert len(named(repo, "Gabriel")) == 2

    # Junção só explícita (WebUI), escolhendo os ids.
    db.execute("INSERT INTO memories(content, person_id) VALUES('y', ?)", (kept,))
    assert identity.merge(kept, final) == final
    assert repo.get(kept) is None
    assert db.fetchone("SELECT person_id FROM memories")["person_id"] == final
    try:
        identity.merge(final, final)
        raise AssertionError("deveria recusar")
    except ValueError:
        pass

    # Apagar (WebUI) remove embeddings, memórias e tira da frente.
    identity.forget(final)
    assert repo.get(final) is None and repo.count_embeddings(final) == 0
    assert db.fetchone("SELECT COUNT(*) AS n FROM memories")["n"] == 0
    assert identity.current_person() is None

    print(
        "nome: promove sem juntar, nome repetido = pessoas distintas, junção só explícita, apagar: ok"
    )


def enroll(identity, clock, name, face, cos=0.8, n=8, **kwargs):

    identity.start_enrollment(name, now=clock.t, **kwargs)
    events = []

    for _ in range(n):
        events += feed(identity, clock, near(face, cos), dt=0.5)

    clock.t += 40
    events += identity.observe(FRAME, None)

    return finished(events)[-1]


def test_two_gabriels_never_mix():

    identity, repo, clock, db = make()
    face_a, face_b = random_unit(), random_unit()

    # Gabriel A se apresenta.
    a = enroll(identity, clock, "Gabriel", face_a)
    assert a["status"] == "ok"
    id_a = a["person_id"]
    count_a = repo.count_embeddings(id_a)
    db.execute("INSERT INTO memories(content, person_id) VALUES('do A', ?)", (id_a,))

    # Outro Gabriel (rosto diferente): pessoa nova, A intacto.
    identity.reset("troca")
    b = enroll(identity, clock, "Gabriel", face_b)
    id_b = b["person_id"]
    assert b["status"] == "ok" and id_b != id_a, (a, b)
    assert repo.count_embeddings(id_a) == count_a
    assert repo.count_embeddings(id_b) == 8
    assert len(named(repo, "Gabriel")) == 2

    # Cada rosto é reconhecido como o seu id.
    identity.reset("teste")
    got = recognized(feed(identity, clock, near(face_a, 0.8), times=2))
    assert got and got[0]["person_id"] == id_a
    identity.reset("teste")
    got = recognized(feed(identity, clock, near(face_b, 0.8), times=2))
    assert got and got[0]["person_id"] == id_b

    # Cadastro dizendo outro nome, com o rosto do A: amostras vão para A
    # (pelo rosto) e o nome dele NÃO muda.
    identity.reset("teste")
    c = enroll(identity, clock, "Pedro", face_a)
    assert c["person_id"] == id_a and repo.get(id_a)["name"] == "Gabriel"
    assert named(repo, "Pedro") == []

    # Dica de pessoa que o rosto não confirma: pessoa nova.
    identity.reset("teste")
    d = enroll(identity, clock, "Gabriel", random_unit(), person_id=id_a)
    assert d["person_id"] not in (id_a, id_b)

    # Correção "não, eu sou X" com A confundido: nunca vai para A.
    identity.reset("teste")
    e = enroll(identity, clock, "Leo", face_a, exclude=id_a)
    assert e["person_id"] not in (id_a, id_b)
    assert repo.get(e["person_id"])["name"] == "Leo"

    # Memória de A continua só com A.
    rows = db.fetchall("SELECT person_id FROM memories")
    assert [r["person_id"] for r in rows] == [id_a]

    print(
        "dois Gabriel: ids, embeddings e memórias separados; rosto decide, nome nunca: ok"
    )


# =========================
# 3. APRESENTAÇÕES POR VOZ
# =========================


def test_parse_phrases():

    cases = {
        "Cosmo, esse sou eu, Gabriel": ("intro", "Gabriel"),
        "esse aqui sou eu o gabriel cosmo": ("intro", "Gabriel"),
        "meu nome é Ana de Souza": ("intro", "Ana de Souza"),
        "oi cosmo me chamo joão pedro prazer": ("intro", "João Pedro"),
        "não, eu sou o Pedro": ("correction", "Pedro"),
        "eu não sou o Pedro, eu sou o Gabriel": ("correction", "Gabriel"),
        "não, é o Flamengo": None,
        "meu nome é muito difícil": None,
        "meu nome é Gabriel e eu tenho dez anos": None,
        "Gabriel": None,
        "eu sou o melhor": None,
    }

    for text, expected in cases.items():
        assert parse(text) == expected, (text, parse(text))

    answers = {
        "Gabriel": ("answer", "Gabriel"),
        "sou o gabriel": ("answer", "Gabriel"),
        "é a Maria": ("answer", "Maria"),
        "nao sei": None,
        "adivinha": None,
        "por que": None,
    }

    for text, expected in answers.items():
        assert parse(text, expecting_answer=True) == expected, (text, parse(text, True))

    from cosmo.cognition.people.introductions import parse_utterance

    assert parse_utterance("Meu nome é Gabriel. E você, qual o seu nome?") == (
        "intro",
        "Gabriel",
        False,
    )
    assert parse_utterance("Eu estou bem também. Meu nome é Gabriel.") == (
        "intro",
        "Gabriel",
        False,
    )
    assert parse_utterance("Meu nome é Gabriel.") == ("intro", "Gabriel", True)
    assert parse_utterance("Oi, Cosmo. Meu nome é Gabriel!") == (
        "intro",
        "Gabriel",
        True,
    )
    assert parse_utterance("Tô bem. Meu nome é difícil de falar.") is None
    assert parse_utterance("Aplausos.") is None

    print("frases: apresentação, correção e resposta (só com pergunta pendente): ok")


class FakeIdentity:
    enabled = True

    def __init__(self, current=None, visible=True):

        self.current = current
        self.visible = visible
        self.enrollments = []
        self.named = []
        self.resets = 0

    def current_person(self):
        return dict(self.current) if self.current else None

    def face_visible(self, now=None, within=5.0):
        return self.visible

    def start_enrollment(
        self, name, person_id=None, now=None, known=False, exclude=None
    ):
        self.enrollments.append((name, person_id))
        self.excluded = exclude

    def name_person(self, person_id, name, now=None):
        self.named.append((person_id, name))
        return person_id

    def reset(self, reason=""):
        self.resets += 1
        self.current = None


def test_introductions_flow():

    db = TestDB()
    repo = PersonRepository(database=db)
    clock = Clock()

    # Ninguém reconhecido: cadastro de pessoa nova.
    ident = FakeIdentity()
    intro = Introductions(
        identity=ident,
        repo=repo,
        cfg=CFG,
        clock=clock,
        rng=random.Random(1),
        vision_running=lambda: True,
    )
    reply = intro.handle_text("Cosmo, esse sou eu, Gabriel")
    assert "Gabriel" in reply and ident.enrollments == [("Gabriel", None)]
    assert intro.handle_text("que horas são") is None

    # Provisória na frente: promove (mesmo id) e cadastra mais amostras.
    ident = FakeIdentity(
        {
            "person_id": 7,
            "name": "visitante 1",
            "provisional": True,
            "confidence": "certo",
        }
    )
    intro = Introductions(
        identity=ident, repo=repo, cfg=CFG, clock=clock, vision_running=lambda: True
    )
    reply = intro.handle_text("meu nome é Ana")
    assert ident.named == [(7, "Ana")] and ident.enrollments == [("Ana", 7)]

    # Nomeada certa: "eu sei".
    ident = FakeIdentity(
        {"person_id": 3, "name": "Gabriel", "provisional": False, "confidence": "certo"}
    )
    intro = Introductions(
        identity=ident, repo=repo, cfg=CFG, clock=clock, vision_running=lambda: True
    )
    reply = intro.handle_text("meu nome é gabriel")
    assert reply.startswith(("Eu sei", "Claro")), reply

    # Correção de nomeada errada: não renomeia, não busca pelo nome e a
    # pessoa confundida (pelo rosto) fica de fora do cadastro.
    reply = intro.handle_text("não, eu sou o Pedro")
    assert ident.named == [] and ident.resets == 1
    assert ident.enrollments[-1] == ("Pedro", None) and ident.excluded == 3
    assert "Pedro" in reply

    # Frases comuns não viram nome.
    for text in (
        "não sei se sou capaz",
        "não sou bobo",
        "meu nome é bonito",
        "me chamo atenção",
        "meu nome é difícil de falar",
    ):
        assert intro.handle_text(text) is None, text

    # Reconhecimento desligado: segue para a conversa.
    ident = FakeIdentity()
    ident.enabled = False
    intro = Introductions(
        identity=ident, repo=repo, cfg=CFG, clock=clock, vision_running=lambda: True
    )
    assert intro.handle_text("meu nome é Ana") is None

    # Fala do Whisper com várias frases (transcrições reais): visitante 1
    # (provisório) na frente; o cadastro começa (renomeia e amostras) e
    # a fala inteira segue para o LLM (None).
    for text in (
        "Meu nome é Gabriel. E você, qual o seu nome?",
        "Eu estou bem também. Meu nome é Gabriel.",
    ):
        ident = FakeIdentity(
            {
                "person_id": 1,
                "name": "visitante 1",
                "provisional": True,
                "confidence": "certo",
            }
        )
        intro = Introductions(
            identity=ident, repo=repo, cfg=CFG, clock=clock, vision_running=lambda: True
        )
        assert intro.handle_text(text) is None, text
        assert ident.named == [(1, "Gabriel")], (text, ident.named)
        assert ident.enrollments == [("Gabriel", 1)], (text, ident.enrollments)

    # Só a apresentação (com vocativo em outra frase): resposta local.
    ident = FakeIdentity()
    intro = Introductions(
        identity=ident, repo=repo, cfg=CFG, clock=clock, vision_running=lambda: True
    )
    reply = intro.handle_text("Oi, Cosmo. Meu nome é Gabriel!")
    assert reply and "Gabriel" in reply and ident.enrollments == [("Gabriel", None)]

    # Frases comuns em fala longa continuam não sendo nome.
    ident = FakeIdentity()
    intro = Introductions(
        identity=ident, repo=repo, cfg=CFG, clock=clock, vision_running=lambda: True
    )
    assert intro.handle_text("Não sei se sou capaz. Meu nome é bonito, né?") is None
    assert ident.enrollments == [] and ident.named == []

    # Câmera contínua parada: "meu nome é" vai para o LLM.
    ident = FakeIdentity()
    intro = Introductions(
        identity=ident, repo=repo, cfg=CFG, clock=clock, vision_running=lambda: False
    )
    assert intro.handle_text("meu nome é Ana") is None and ident.enrollments == []

    print("apresentação: nova, promove provisória, 'eu sei', correção sem renomear: ok")


def test_whisper_intro_end_to_end():
    """
    Caso real (2026-12-07): visitante 1 reconhecido com certeza diz
    "Meu nome é Gabriel. E você, qual o seu nome?". A fala vai ao LLM, o
    visitante vira Gabriel (mesmo id) e o cadastro junta amostras nele.
    """

    identity, repo, clock, _ = make()
    face = random_unit()
    feed(identity, clock, near(face, 0.9), times=6)
    visitor = identity.current_person()
    assert visitor["provisional"] and visitor["name"] == "visitante 1"
    before = repo.count_embeddings(visitor["person_id"])

    intro = Introductions(
        identity=identity, repo=repo, cfg=CFG, clock=clock, vision_running=lambda: True
    )

    assert intro.handle_text("Meu nome é Gabriel. E você, qual o seu nome?") is None
    assert identity.enrollment is not None
    assert repo.get(visitor["person_id"])["name"] == "Gabriel"

    events = []
    for _ in range(8):
        events += feed(identity, clock, near(face, 0.8), dt=0.5)

    done = finished(events)
    assert done and done[0]["status"] == "ok", done
    assert done[0]["person_id"] == visitor["person_id"] and done[0]["name"] == "Gabriel"
    assert repo.count_embeddings(visitor["person_id"]) == before + 8
    assert len(repo.list()) == 1

    print(
        "fala do Whisper com apresentação no meio: LLM responde, visitante 1 vira Gabriel com +8 amostras: ok"
    )


def test_ask_name_and_answer():

    db = TestDB()
    repo = PersonRepository(database=db)
    clock = Clock()
    pid = repo.create("visitante 1", provisional=True, now=clock.t)

    ident = FakeIdentity(
        {
            "person_id": pid,
            "name": "visitante 1",
            "provisional": True,
            "confidence": "certo",
        }
    )
    intro = Introductions(
        identity=ident, repo=repo, cfg=CFG, clock=clock, vision_running=lambda: True
    )

    # Só 1 aparição: ainda não pergunta.
    assert intro.ask_candidate() is None
    repo.seen(pid, clock.t, new_sighting=True)
    assert intro.ask_candidate()["id"] == pid

    # "acho que é" não pergunta.
    ident.current["confidence"] = "acho"
    assert intro.ask_candidate() is None
    ident.current["confidence"] = "certo"

    intro.mark_asked(pid)
    assert repo.get(pid)["ask_count"] == 1
    assert intro.ask_candidate() is None  # cooldown

    # Resposta solta vale na janela.
    reply = intro.handle_text("sou o Gabriel")
    assert ident.named == [(pid, "Gabriel")], ident.named
    assert ident.enrollments == [("Gabriel", pid)]
    assert "Gabriel" in reply and intro.pending is None

    # Sem pergunta pendente (ou expirada), "Gabriel" sozinho é conversa.
    assert intro.handle_text("Gabriel") is None
    intro.mark_asked(pid)
    clock.t += 120
    assert intro.handle_text("Gabriel") is None

    # Respostas comuns não são nome.
    for text in ("pode ser", "como assim", "hã", "esqueci", "vamos brincar", "tô bem"):
        intro.mark_asked(pid)
        assert intro.handle_text(text) is None, text

    # Outra pessoa na frente na hora da resposta: descarta (não junta).
    intro.mark_asked(pid)
    ident.current = {
        "person_id": pid + 1,
        "name": "visitante 2",
        "provisional": True,
        "confidence": "certo",
    }
    named_before = list(ident.named)
    assert intro.handle_text("Gabriel") is None
    assert ident.named == named_before and intro.pending is None
    ident.current = {
        "person_id": pid,
        "name": "visitante 1",
        "provisional": True,
        "confidence": "certo",
    }

    # Teto de perguntas.
    repo.db.execute("UPDATE persons SET ask_count = 2 WHERE id = ?", (pid,))
    clock.t += 7 * 3600
    repo.mark_asked(pid, clock.t - 7 * 3600)
    assert repo.get(pid)["ask_count"] == 3
    assert intro.ask_candidate() is None

    print(
        "'quem é você?': só recorrente e certo, cooldown, teto, resposta na janela: ok"
    )


def test_behavior_quem_e_voce():

    from cosmo.cognition.behavior.catalog import load_catalog
    from cosmo.tests.test_behavior_engine import make_engine, tick

    class People:
        def __init__(self):
            self.person = {"id": 5, "name": "visitante 1"}
            self.asked = []

        def ask_candidate(self, now=None):
            return self.person

        def mark_asked(self, person_id, now=None):
            self.asked.append(person_id)
            self.person = None

    catalog = [b for b in load_catalog() if b.id == "quem_e_voce"]
    assert catalog, "quem_e_voce no catálogo"

    engine, clock = make_engine(hour=15, catalog=catalog)
    people = People()
    engine._people = people

    # Ninguém presente: não pergunta.
    assert tick(engine) is None
    asyncio.run(engine.on_person_appeared({"face_count": 1}))
    result = tick(engine)
    assert result is not None and result.id == "quem_e_voce", result
    assert people.asked == [5]
    assert "?" in engine._speaker.calls[-1][1]

    # Silêncio noturno respeitado.
    engine2, clock2 = make_engine(hour=23, catalog=catalog)
    engine2._people = People()
    asyncio.run(engine2.on_person_appeared({"face_count": 1}))
    assert tick(engine2) is None and engine2.last_block == "quiet_hours"

    print(
        "comportamento quem_e_voce: só com visitante, marca a pergunta, respeita silêncio: ok"
    )


def test_enrollment_announcer():

    from cosmo.cognition.people.announcer import announce, message_for

    rng = random.Random(3)

    text, emotion = message_for({"status": "ok", "name": "Gabriel"}, rng)
    assert "Gabriel" in text and emotion == "feliz", text
    text, _ = message_for({"status": "ok", "name": "Gabriel", "known": True}, rng)
    assert "Gabriel" in text and ("melhor" in text or "mais" in text), text
    for status in ("incompleto", "erro"):
        text, _ = message_for({"status": status, "name": "Gabriel"}, rng)
        assert "chega mais" in text.lower(), text

    class FakeClock:
        t = 0.0

        def __call__(self):
            return self.t

    async def run(free_after, wait):

        clock = FakeClock()
        spoken = []
        checks = {"n": 0}

        def can_speak():
            checks["n"] += 1
            clock.t += 1.0
            return checks["n"] > free_after

        async def speak(text, emotion):
            spoken.append((text, emotion))

        result = await announce(
            {"status": "ok", "name": "Ana"},
            can_speak=can_speak,
            speak=speak,
            wait_seconds=wait,
            poll_seconds=0,
            clock=clock,
            rng=random.Random(1),
        )

        return result, spoken, checks["n"]

    # Ocupado (janela/fala): espera a brecha e só então fala, uma vez.
    result, spoken, checks = asyncio.run(run(free_after=5, wait=30))
    assert result and len(spoken) == 1 and checks == 6, (result, spoken, checks)
    assert "Ana" in spoken[0][0]

    # Sem brecha no prazo: desiste calado.
    result, spoken, _ = asyncio.run(run(free_after=100, wait=10))
    assert not result and spoken == []

    # De verdade: não fala com o runtime ocupado nem com conversa aberta.
    from cosmo.cognition.people import announcer as announcer_module
    from cosmo.core.runtime.runtime_state import runtime_state

    runtime_state.set_speaking("outra coisa")
    try:
        assert announcer_module._can_speak() is False
    finally:
        runtime_state.set_idle()
    assert announcer_module._can_speak() is True

    # O listener da visão encaminha o evento para o aviso.
    from cosmo.core.events.async_event_bus import async_event_bus
    from cosmo.core.events.listeners import vision_listener

    vision_listener.register(async_event_bus)

    assert any(
        getattr(h, "__name__", "") == "on_enrollment_finished"
        for h in async_event_bus.listeners.get(FACE_ENROLLMENT_FINISHED, [])
    )

    print(
        "aviso do cadastro: frases locais, espera o idle sem falar por cima, desiste no prazo: ok"
    )


def test_world_context_names():

    class Engine:
        present = True
        enabled = False

        def current_mood(self):
            return None

    class NoWeather:
        def line(self):
            return ""

    cases = [
        (None, "Tem alguém na sua frente agora."),
        (
            {"name": "Gabriel", "provisional": False, "confidence": "certo"},
            "Gabriel está na sua frente agora.",
        ),
        (
            {"name": "Gabriel", "provisional": False, "confidence": "acho"},
            "Acho que é Gabriel na sua frente agora.",
        ),
        (
            {"name": "visitante 2", "provisional": True, "confidence": "certo"},
            "Tem alguém na sua frente que você já viu, mas não sabe o nome.",
        ),
    ]

    for person, expected in cases:
        ctx = WorldContext(
            weather=NoWeather(),
            engine_getter=lambda: Engine(),
            person_getter=lambda person=person: person,
        )

        assert ctx.line() == expected, (ctx.line(), expected)
        assert ctx.line(compact=True) == expected

    # Ninguém presente: nada, mesmo com pessoa "lembrada".
    absent = Engine()
    absent.present = False
    ctx = WorldContext(
        weather=NoWeather(),
        engine_getter=lambda: absent,
        person_getter=lambda: cases[1][0],
    )
    assert ctx.line() == ""

    print("contexto do mundo: quem está na frente pelo nome: ok")


# =========================
# 4. CÂMERA CONTÍNUA
# =========================


def test_stream_calls_identity():

    from cosmo.tests.test_vision_f26 import Env, static_frame

    class Recorder:
        def __init__(self):
            self.calls = []
            self.resets = 0
            self.enrollment = None

        def observe(self, frame, detection, now=None):
            self.calls.append((frame.shape, detection is not None))
            return []

        def reset(self, reason=""):
            self.resets += 1

        def snapshot(self):
            return {"enabled": True}

    with Env() as env:
        recorder = Recorder()
        env.stream.identity = recorder

        env.detector.script = [1] * 20
        env.run_for(3.0, static_frame)

        # Frame colorido (a câmera é grayscale) e detecção com rosto.
        assert recorder.calls, "observe chamado"
        assert any(shape == (480, 640, 3) and has for shape, has in recorder.calls)

        # Saiu: some quem estava.
        env.detector.script = []
        events = env.run_for(20.0, static_frame)
        assert PERSON_LEFT in [name for name, _ in events]
        assert recorder.resets >= 1

        # Cadastro: rosto na cadência do stream (4 fps).
        recorder.enrollment = {"name": "x"}
        before = env.detector.calls
        env.run_for(2.0, static_frame)
        assert env.detector.calls - before >= 7, env.detector.calls - before

        assert env.stream.snapshot()["recognition"] == {"enabled": True}

    print(
        "câmera contínua: reconhecimento com o frame colorido, reset na saída, cadastro a 4 fps: ok"
    )


# =========================
# 5. WEBUI
# =========================


def test_webui_persons():

    from fastapi.testclient import TestClient

    import cosmo.vision.recognition.identity as identity_module
    import cosmo.data.database.repositories.person_repository as repo_module

    from cosmo.interfaces.webui.webui_app import app

    identity, repo, clock, _ = make()
    original_identity = identity_module.face_identity
    original_repo = repo_module.person_repository
    identity_module.face_identity = identity
    repo_module.person_repository = repo

    try:
        client = TestClient(app)

        page = client.get("/pessoas")
        assert page.status_code == 200 and "Pessoas" in page.text
        assert "Somente leitura" not in page.text and "exceto Pessoas" in page.text

        face = random_unit()
        feed(identity, clock, near(face, 0.9), times=5)
        data = client.get("/api/persons").json()
        assert len(data["pessoas"]) == 1
        person = data["pessoas"][0]
        assert person["provisoria"] and person["amostras"] == 4 and person["na_frente"]

        r = client.post(f"/api/persons/{person['id']}/rename", json={"nome": "Gabriel"})
        assert r.status_code == 200, r.text
        data = client.get("/api/persons").json()
        assert data["pessoas"][0]["nome"] == "Gabriel"
        assert not data["pessoas"][0]["provisoria"]

        assert (
            client.post(
                f"/api/persons/{person['id']}/rename", json={"nome": " "}
            ).status_code
            == 400
        )
        assert (
            client.post("/api/persons/999/rename", json={"nome": "X"}).status_code
            == 404
        )

        # Outro "Gabriel": nome repetido aparece com o id; renomear não junta.
        identity.reset("troca")
        feed(identity, clock, near(random_unit(), 0.9), times=5)
        other = identity.current_person()["person_id"]
        r = client.post(f"/api/persons/{other}/rename", json={"nome": "Gabriel"})
        assert r.status_code == 200, r.text
        people = client.get("/api/persons").json()["pessoas"]
        assert len(people) == 2 and all(p["nome_repetido"] for p in people)
        assert {p["rotulo"] for p in people} == {
            f"Gabriel #{person['id']}",
            f"Gabriel #{other}",
        }

        # Juntar só por ação explícita, escolhendo o id.
        assert (
            client.post(f"/api/persons/{other}/merge", json={"com": other}).status_code
            == 400
        )
        assert client.post(f"/api/persons/{other}/merge", json={}).status_code == 400
        r = client.post(f"/api/persons/{other}/merge", json={"com": person["id"]})
        assert r.status_code == 200, r.text
        people = client.get("/api/persons").json()["pessoas"]
        assert len(people) == 1 and not people[0]["nome_repetido"]
        assert people[0]["rotulo"] == "Gabriel"

        r = client.delete(f"/api/persons/{person['id']}")
        assert r.status_code == 200
        assert client.get("/api/persons").json()["pessoas"] == []
        assert repo.count_embeddings(person["id"]) == 0

        assert client.get("/static/js/persons.js").status_code == 200

    finally:
        identity_module.face_identity = original_identity
        repo_module.person_repository = original_repo

    print(
        "WebUI: Pessoas com id, nome repetido destacado, renomear sem juntar, juntar explícito, apagar: ok"
    )


# =========================
# 6. MODELOS DE VERDADE (imagens de exemplo)
# =========================

IMAGES = Path.home() / "staging" / "faces_test"


def test_real_models():

    import cv2

    from cosmo.vision.detection.face_detector import face_detector
    from cosmo.vision.recognition.face_embedder import face_embedder

    demo = IMAGES / "sface_demo.jpg"

    if not demo.exists() or face_detector.backend != "yunet" or not face_embedder.ready:
        print(f"modelos reais: pulado (sem {demo} ou sem os modelos)")

        return

    metrics = {
        "image_quality": "ok",
        "brightness_mean": 120.0,
        "dark_ratio": 0.0,
        "blur_score": 200.0,
    }

    image = cv2.imread(str(demo))
    left = np.ascontiguousarray(image[:, :512])
    right = cv2.resize(image[:, 512:], None, fx=2, fy=2)

    # YuNet devolve caixas e pontos na escala do frame original.
    found = face_detector.detect(left, image_metrics=metrics, verbose=False)
    assert found["face_count"] == 1, found["face_count"]
    face = found["faces"][0]
    assert face["width"] >= 80 and len(face["landmarks"]) == 15
    assert 230 <= face["x"] <= 270, face["x"]

    # Cinza (como a câmera entrega) também detecta.
    gray = cv2.cvtColor(left, cv2.COLOR_BGR2GRAY)
    assert (
        face_detector.detect(gray, image_metrics=metrics, verbose=False)["face_count"]
        == 1
    )

    # Foto de grupo: rostos de ~55 px; o YuNet roda no tamanho inteiro.
    width = face_detector.yunet_input_width
    max_results = face_detector.max_results
    face_detector.yunet_input_width = 2000
    face_detector.max_results = 10

    try:
        group = face_detector.detect(
            right,
            image_metrics=metrics,
            verbose=False,
            min_size=40,
            min_area_ratio=0.001,
        )
    finally:
        face_detector.yunet_input_width = width
        face_detector.max_results = max_results

    assert group["face_count"] >= 3, group["face_count"]

    reference, sharp = face_embedder.embed(left, face["landmarks"])
    assert sharp > 25, sharp

    sims = []

    for other in group["faces"]:
        vector, _ = face_embedder.embed(right, other["landmarks"])
        sims.append((round(float(reference @ vector), 3), other["x"]))

    sims.sort(reverse=True)
    print(f"  SFace cos (mesma pessoa primeiro): {sims}")
    assert sims[0][0] >= 0.42, sims
    assert all(score < 0.42 for score, _ in sims[1:]), sims

    # Cadastro + reconhecimento com o pipeline inteiro (banco temporário).
    db = TestDB()
    repo = PersonRepository(database=db)
    clock = Clock()
    identity = FaceIdentity(
        repo=repo,
        embedder=face_embedder,
        cfg=dict(CFG, enroll_dedup_similarity=0.999),
        clock=clock,
    )

    identity.start_enrollment("Modelo", now=clock.t)

    variants = []
    for angle in (-8, -4, 0, 4, 8):
        for gain in (0.8, 1.15):
            matrix = cv2.getRotationMatrix2D((256, 256), angle, 1.0)
            img = cv2.warpAffine(left, matrix, (512, 512))
            variants.append(cv2.convertScaleAbs(img, alpha=gain))

    events = []
    for img in variants:
        events += identity.observe(
            img, face_detector.detect(img, image_metrics=metrics, verbose=False)
        )
        clock.t += 0.5

    clock.t += 31
    events += identity.observe(left, None)
    got = recognized(events)
    assert got and got[0]["name"] == "Modelo", identity.last_enrollment
    person_id = got[0]["person_id"]
    print(f"  cadastro: {repo.count_embeddings(person_id)} amostras")

    # Outra foto da mesma pessoa (no grupo, maior rosto à direita).
    identity.reset("teste")
    target_x = sims[0][1]
    crop = right[:, max(target_x - 150, 0) : target_x + 250]
    crop = cv2.resize(crop, None, fx=1.6, fy=1.6)
    events = []
    for _ in range(3):
        events += identity.observe(
            crop,
            face_detector.detect(
                crop, image_metrics=metrics, verbose=False, min_area_ratio=0.001
            ),
        )
        clock.t += 1.1
    got = recognized(events)
    assert got and got[0]["person_id"] == person_id, (got, identity.last_result)
    print(
        f"  reconhecido em outra foto: {got[0]['confidence']} cos {got[0]['similarity']}"
    )

    # Lena e Messi: não são a pessoa.
    for name in ("lena.jpg", "messi5.jpg"):
        img = cv2.imread(str(IMAGES / name))
        if img is None:
            continue
        det = face_detector.detect(
            img,
            image_metrics=metrics,
            verbose=False,
            min_size=20,
            min_area_ratio=0.0005,
        )
        if det["faces"]:
            vector, _ = face_embedder.embed(img, det["faces"][0]["landmarks"])
            _, score, level = identity.match(vector)
            assert level is None, (name, score)

    # Tempo no i3: YuNet a 320 px + SFace por rosto.
    frame = cv2.resize(left, (640, 480))
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    face_detector.detect(gray, image_metrics=metrics, verbose=False)
    start = time.perf_counter()
    for _ in range(10):
        det = face_detector.detect(gray, image_metrics=metrics, verbose=False)
    yunet_ms = (time.perf_counter() - start) * 100
    sface_ms = None
    if det["faces"]:
        start = time.perf_counter()
        for _ in range(5):
            face_embedder.embed(frame, det["faces"][0]["landmarks"])
        sface_ms = (time.perf_counter() - start) * 200
    print(f"  tempo: YuNet {yunet_ms:.1f} ms (640x480 -> 320), SFace {sface_ms} ms")

    print(
        "modelos reais: YuNet acha o rosto, SFace separa a mesma pessoa das outras: ok"
    )


def main():

    test_repository_schema_and_crud()
    test_unknown_recurring_becomes_visitor()
    test_thresholds_confirmation_and_rate()
    test_sightings_and_seen()
    test_enrollment()
    test_name_never_merges_and_forget()
    test_two_gabriels_never_mix()
    test_parse_phrases()
    test_introductions_flow()
    test_whisper_intro_end_to_end()
    test_ask_name_and_answer()
    test_behavior_quem_e_voce()
    test_enrollment_announcer()
    test_world_context_names()
    test_stream_calls_identity()
    test_webui_persons()
    test_real_models()

    print("test_face_recognition: OK")


if __name__ == "__main__":
    main()
