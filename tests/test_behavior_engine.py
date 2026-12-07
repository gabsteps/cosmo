"""
BehaviorEngine (F2.1-F2.5) com relógio simulado e tick acelerado: seleção,
cooldown, limite por hora, silêncio noturno, "fica quieto"/"pode falar",
nada durante a conversa, eventos da visão, drives subindo e descendo,
persistência, humor do rosto, fala via LLM e a fala de verdade abrindo
a sessão para a janela de continuação. Sem som, sem rede.
"""

import asyncio
import json
import random
import tempfile

from datetime import datetime, timedelta
from pathlib import Path

from cosmo.cognition.behavior.behavior_engine import BehaviorEngine, behavior_engine

from cosmo.cognition.behavior.catalog import Behavior, load_catalog, render

from cosmo.cognition.behavior.drives import BOREDOM, CURIOSITY, ENERGY, SOCIABILITY

from cosmo.core.runtime.runtime_state import runtime_state

from cosmo.cognition.conversation.conversation_session import conversation_session

from cosmo.core.commands.local_command_parser import local_command_parser

from cosmo.core.commands.local_command_handler import local_command_handler


TMP = Path(tempfile.mkdtemp(prefix="cosmo_behavior_test_"))

BASE_DAY = datetime(2026, 12, 7, 0, 0)


class Clock:
    """Relógio simulado: epoch fictício e a hora local correspondente."""

    def __init__(self, hour: int, minute: int = 0):

        self.t = 1_000_000.0
        self.base_t = self.t
        self.base = BASE_DAY.replace(hour=hour, minute=minute)

    def __call__(self) -> float:

        return self.t

    def now(self) -> datetime:

        return self.base + timedelta(seconds=self.t - self.base_t)

    def advance(self, seconds: float) -> None:

        self.t += seconds


class Speaker:
    def __init__(self):

        self.calls = []

    def __call__(self, behavior, text, emotion):

        self.calls.append((behavior.id, text, emotion))


CFG = {
    "enabled": True,
    "tick_seconds": 5,
    "quiet_hours": [23, 8],
    "max_per_hour": 6,
    "min_gap_seconds": 120,
    "idle_grace_seconds": 30,
    "startup_grace_seconds": 0,
    "event_ttl_seconds": 90,
    "pause_minutes": 30,
    "evening_start_hour": 21,
    "save_interval_seconds": 60,
    "llm_retry_seconds": 300,
}


_counter = 0


class NoCuriosity:
    """Curiosidade (F3.8) sem perguntas: os casos daqui não dependem dela."""

    def next_question(self, now=None, person_id=None):
        return None

    def mark_asked(self, item, spoken, now=None):
        pass


def make_engine(hour=14, catalog=None, cfg=None, llm=None, sysinfo=None, speaker=None):

    global _counter

    _counter += 1

    clock = Clock(hour)

    settings = dict(CFG)
    settings.update(cfg or {})

    engine = BehaviorEngine(
        cfg=settings,
        catalog=catalog,
        clock=clock,
        now_fn=clock.now,
        state_path=TMP / f"drives_{_counter}.json",
        speaker=speaker or Speaker(),
        llm=llm,
        sysinfo=sysinfo or (lambda: (10.0, 50.0)),
        rng=random.Random(1),
        curiosity=NoCuriosity(),
    )

    # Silêncio "antigo": a espera depois de atividade já passou.
    engine.last_activity_at = clock.t - 3600

    return engine, clock


def tick(engine):

    return asyncio.run(engine.tick())


def ids(engine):

    return [call[0] for call in engine._speaker.calls]


def b(id_, priority=10, cooldown_s=0.0, **kw):

    kw.setdefault("templates", [f"fala {id_}"])

    return Behavior(id=id_, priority=priority, cooldown_s=cooldown_s, **kw)


# ---------------------------------------------------------------------
# Casos
# ---------------------------------------------------------------------


def test_selection_and_no_repeat():

    engine, clock = make_engine(catalog=[b("baixo", 10), b("alto", 20)])

    assert tick(engine).id == "alto"

    # Intervalo mínimo entre falas.
    clock.advance(60)
    assert tick(engine) is None
    assert engine.last_block == "min_gap"

    # Nunca a mesma iniciativa em sequência: agora vai a outra.
    clock.advance(70)
    assert tick(engine).id == "baixo"

    clock.advance(130)
    assert tick(engine).id == "alto"

    assert ids(engine) == ["alto", "baixo", "alto"]


def test_cooldown():

    engine, clock = make_engine(
        catalog=[
            b("x", 20, cooldown_s=600),
            b("y", 10, cooldown_s=0),
        ]
    )

    assert tick(engine).id == "x"

    clock.advance(130)
    assert tick(engine).id == "y"

    # x ainda no cooldown e y acabou de falar: ninguém.
    clock.advance(130)
    assert tick(engine) is None
    assert engine.last_block is None

    clock.advance(400)
    assert tick(engine).id == "x"


def test_hourly_limit():

    engine, clock = make_engine(
        catalog=[b("a", 10), b("b", 10)], cfg={"min_gap_seconds": 0}
    )

    spoken = 0

    for _ in range(40):
        if tick(engine):
            spoken += 1

        clock.advance(60)

    # 40 minutos: no máximo 6.
    assert spoken == 6, spoken
    assert engine.last_block == "hourly_limit"

    # Uma hora depois da 1ª fala, abre vaga de novo.
    clock.advance(25 * 60)
    assert tick(engine) is not None


def test_quiet_hours():

    for hour, minute, allowed in (
        (23, 0, False),
        (2, 30, False),
        (7, 59, False),
        (8, 0, True),
        (22, 59, True),
    ):
        engine, clock = make_engine(catalog=[b("a")])
        clock.base = BASE_DAY.replace(hour=hour, minute=minute)

        result = tick(engine)

        assert (result is not None) == allowed, (hour, minute, engine.last_block)

        if not allowed:
            assert engine.last_block == "quiet_hours"


def test_pause_and_resume():

    engine, clock = make_engine(catalog=[b("a"), b("b")])

    engine.pause()
    assert engine.is_paused()
    assert tick(engine) is None
    assert engine.last_block == "paused"

    clock.advance(29 * 60)
    assert tick(engine) is None

    clock.advance(2 * 60)
    assert tick(engine) is not None

    engine.pause()
    assert engine.resume() is True
    assert engine.resume() is False

    # Comando local, frase inteira.
    for text in (
        "fica quieto",
        "Cosmo, fica quieto!",
        "fica quietinho um pouco",
        "para de falar, por favor",
        "silêncio",
    ):
        assert local_command_parser.parse(text) == "behavior_pause", text

    for text in ("pode falar", "cosmo, pode voltar a falar", "volta a falar"):
        assert local_command_parser.parse(text) == "behavior_resume", text

    for text in (
        "fica quieto que eu vou te contar uma coisa",
        "você sabe ficar quieto?",
        "pode falar mais alto",
        "pode parar",
    ):
        assert local_command_parser.parse(text) not in (
            "behavior_pause",
            "behavior_resume",
        ), text

    # O handler usa o motor global.
    behavior_engine.resume()
    assert local_command_handler.handle("behavior_resume") is None
    assert local_command_handler.handle("behavior_pause")
    assert behavior_engine.is_paused()
    assert local_command_handler.handle("behavior_resume")
    assert not behavior_engine.is_paused()

    # "Fica quieto" na conversa (frase de encerramento, sem LLM).
    from cosmo.cognition.conversation.conversation_pipeline import conversation_pipeline

    conversation_pipeline._pause_behavior_if_asked("fica quieto")
    assert behavior_engine.is_paused()

    behavior_engine.resume()
    conversation_pipeline._pause_behavior_if_asked("agora não")
    assert not behavior_engine.is_paused()


def test_nothing_during_conversation():

    engine, clock = make_engine(catalog=[b("a"), b("b")])

    runtime_state.add_mode_listener(engine.on_mode)

    try:
        for enter, mode in (
            (runtime_state.set_wake_detected, "wake_detected"),
            (runtime_state.set_listening, "listening"),
            (runtime_state.set_transcribing, "transcribing"),
            (runtime_state.set_thinking, "thinking"),
            (runtime_state.set_speaking, "speaking"),
            (runtime_state.set_follow_up, "follow_up"),
        ):
            enter()
            assert tick(engine) is None
            assert engine.last_block == f"mode:{mode}", engine.last_block

        runtime_state.set_idle()

        # Logo depois da conversa: espera idle_grace_seconds.
        assert tick(engine) is None
        assert engine.last_block == "recent_activity"

        clock.advance(31)

        # Sessão aberta (ex.: entre a fala e a janela) também bloqueia.
        conversation_session.current = object()
        assert tick(engine) is None
        assert engine.last_block == "conversation"
        conversation_session.current = None

        assert tick(engine) is not None

        # Wake word enquanto o LLM pensa: desiste antes de falar.
        async def slow_llm(behavior):
            runtime_state.set_listening()
            return "nunca falado"

        engine2, clock2 = make_engine(
            catalog=[b("pensa", cost="llm", instruction="x", templates=[])],
            llm=slow_llm,
        )

        assert tick(engine2) is not None
        assert engine2._speaker.calls == []
        assert engine2.last_behavior_id is None

    finally:
        runtime_state._mode_listeners.remove(engine.on_mode)
        runtime_state.set_idle()


def test_drives_up_and_down():

    engine, clock = make_engine(catalog=[])

    drives = engine.drives
    drives.values.update({ENERGY: 50, BOREDOM: 20, CURIOSITY: 30, SOCIABILITY: 30})

    tick(engine)

    # 30 min de silêncio à tarde: tédio sobe, energia recupera parada.
    for _ in range(360):
        clock.advance(5)
        tick(engine)

    assert drives.get(BOREDOM) > 40, drives.snapshot()
    assert drives.get(ENERGY) > 55, drives.snapshot()

    # Interação: tédio cai, energia gasta.
    boredom, energy = drives.get(BOREDOM), drives.get(ENERGY)
    engine.on_mode(runtime_state.THINKING)
    assert drives.get(BOREDOM) < boredom - 20
    assert drives.get(ENERGY) < energy

    # Pessoa aparece: sociabilidade sobe; movimento: curiosidade sobe.
    social, curious = drives.get(SOCIABILITY), drives.get(CURIOSITY)
    asyncio.run(engine.on_person_appeared({"at": clock.t, "face_count": 1}))
    asyncio.run(engine.on_motion({"at": clock.t}))
    assert drives.get(SOCIABILITY) > social + 20
    assert drives.get(CURIOSITY) > curious + 15

    # Curiosidade volta devagar para a base.
    curious = drives.get(CURIOSITY)
    clock.advance(600)
    tick(engine)
    assert drives.get(CURIOSITY) < curious

    # Noite (21h-23h): energia cai; silêncio (23h-8h): recupera.
    night, nclock = make_engine(hour=21, catalog=[])
    night.drives.values[ENERGY] = 60
    tick(night)
    for _ in range(60):
        nclock.advance(60)
        tick(night)
    assert night.drives.get(ENERGY) < 40, night.drives.snapshot()

    low = night.drives.get(ENERGY)
    for _ in range(120):
        nclock.advance(60)
        tick(night)
    assert nclock.now().hour >= 23 or nclock.now().hour < 8
    assert night.drives.get(ENERGY) > low

    # Limites 0..100.
    for _ in range(20):
        engine.on_mode(runtime_state.THINKING)
    assert drives.get(BOREDOM) == 0.0
    engine.drives.apply({SOCIABILITY: 500})
    assert drives.get(SOCIABILITY) == 100.0


def test_persistence():

    engine, clock = make_engine(catalog=[b("a"), b("b")])

    assert tick(engine).id in ("a", "b")

    engine.drives.values.update({ENERGY: 12.5, BOREDOM: 88})

    engine.pause()

    assert engine.save()

    data = json.loads(engine.state_path.read_text())
    assert data["drives"][ENERGY] == 12.5

    again = BehaviorEngine(
        cfg=dict(CFG),
        catalog=[b("a"), b("b")],
        clock=clock,
        now_fn=clock.now,
        state_path=engine.state_path,
        speaker=Speaker(),
    )
    again.load()

    assert again.drives.get(ENERGY) == 12.5
    assert again.drives.get(BOREDOM) == 88
    assert again.is_paused()
    assert again.last_behavior_id == engine.last_behavior_id
    assert again.spoken_last_hour() == 1

    # Arquivo quebrado: começa do padrão, sem exceção.
    broken = TMP / "broken.json"
    broken.write_text("{nada")
    fresh = BehaviorEngine(
        cfg=dict(CFG), catalog=[], clock=clock, now_fn=clock.now, state_path=broken
    )
    fresh.load()
    assert fresh.drives.get(ENERGY) == 80.0


def test_catalog_and_vision_events():

    catalog = load_catalog()

    assert len(catalog) >= 8, [item.id for item in catalog]
    assert {
        "bom_dia",
        "cumprimentar",
        "quem_ta_ai",
        "tedio",
        "pensamento_curioso",
        "sono_noite",
    } <= {item.id for item in catalog}

    assert (
        render("{saudacao}! Voltou?", {"saudacao": "boa tarde"}) == "Boa tarde! Voltou?"
    )
    assert render("Oi! {saudacao}!", {"saudacao": "boa tarde"}) == "Oi! Boa tarde!"

    # Manhã: 1ª presença do dia -> bom dia.
    engine, clock = make_engine(hour=9, catalog=catalog)

    assert tick(engine) is None  # ninguém ainda

    asyncio.run(engine.on_person_appeared({"at": clock.t, "face_count": 1}))
    assert tick(engine).id == "bom_dia"

    # Saiu e voltou 15 min depois: cumprimento comum (bom dia não repete).
    clock.advance(60)
    asyncio.run(engine.on_person_left({"at": clock.t, "duration_s": 60}))
    clock.advance(15 * 60)
    asyncio.run(engine.on_person_appeared({"at": clock.t, "face_count": 1}))
    # F4 R2: o cumprimento sem nome espera 6 s pelo reconhecimento.
    assert tick(engine) is None
    clock.advance(6)
    result = tick(engine)
    assert result.id == "cumprimentar", result
    assert "bom dia" in engine._speaker.calls[-1][1].lower()

    # Voltou logo (2 min fora): não cumprimenta de novo.
    clock.advance(200)
    asyncio.run(engine.on_person_left({"at": clock.t}))
    clock.advance(120)
    asyncio.run(engine.on_person_appeared({"at": clock.t}))
    assert tick(engine) is None

    # O evento expira.
    clock.advance(200)
    assert tick(engine) is None
    assert "person_appeared" not in engine.pending_events

    # Movimento sem ninguém: "quem tá aí?".
    engine2, clock2 = make_engine(hour=15, catalog=catalog)
    asyncio.run(engine2.on_person_left({"at": clock2.t}))
    asyncio.run(engine2.on_motion({"at": clock2.t}))
    assert tick(engine2).id == "quem_ta_ai"

    # Escuro (desconhecido): sem iniciativas de presença. A visão só manda
    # movimento enxergando, então ele tira o motor do "unknown".
    engine3, clock3 = make_engine(hour=15, catalog=catalog)
    asyncio.run(engine3.on_presence_unknown({}))
    assert engine3.snapshot()["presence"] == "unknown"
    asyncio.run(engine3.on_motion({"at": clock3.t}))
    assert engine3.snapshot()["presence"] == "absent"
    assert tick(engine3).id == "quem_ta_ai"

    # PRESENCE_RESTORED (luz voltou/boot): sai do "unknown" para ausente,
    # sem contar como saída (nada de last_left_at nem person_left).
    engine9, clock9 = make_engine(hour=15, catalog=catalog)
    assert engine9.snapshot()["presence"] == "unknown"
    asyncio.run(
        engine9.on_presence_restored(
            {"at": clock9.t, "face_count": 0, "state": "absent", "unknown_s": 500.0}
        )
    )
    assert engine9.snapshot()["presence"] == "absent"
    assert engine9.last_left_at is None
    assert "person_left" not in engine9.pending_events
    asyncio.run(engine9.on_motion({"at": clock9.t}))
    assert tick(engine9).id == "quem_ta_ai"

    # Escureceu com a pessoa à vista, a luz voltou (RESTORED) e ela segue
    # ali (APPEARED): sem novo cumprimento.
    engine10, clock10 = make_engine(hour=15, catalog=catalog)
    asyncio.run(engine10.on_person_appeared({"face_count": 1}))
    engine10.pending_events.clear()
    asyncio.run(engine10.on_presence_unknown({"previous": "present"}))
    clock10.advance(60)
    asyncio.run(engine10.on_presence_restored({"state": "absent"}))
    asyncio.run(engine10.on_person_appeared({"face_count": 1}))
    assert engine10.present is True
    assert "person_appeared" not in engine10.pending_events

    # Escureceu com a pessoa à vista e a luz voltou (PERSON_APPEARED
    # sem PERSON_LEFT): não é chegada, não cumprimenta de novo.
    engine7, clock7 = make_engine(hour=15, catalog=catalog)
    asyncio.run(engine7.on_person_appeared({"face_count": 1}))
    clock7.advance(6)
    assert tick(engine7).id == "cumprimentar"
    clock7.advance(600)
    asyncio.run(
        engine7.on_presence_unknown(
            {"at": clock7.t, "face_count": 0, "previous": "present"}
        )
    )
    assert engine7.snapshot()["presence"] == "unknown"
    clock7.advance(300)
    asyncio.run(engine7.on_person_appeared({"face_count": 1}))
    assert engine7.present is True
    assert "person_appeared" not in engine7.pending_events
    assert tick(engine7) is None
    assert len(engine7._speaker.calls) == 1

    # O flag do escuro expira (dark_presence_ttl_seconds): passado o
    # prazo, a aparição conta como chegada.
    engine8, clock8 = make_engine(hour=15, catalog=catalog)
    asyncio.run(engine8.on_person_appeared({"face_count": 1}))
    asyncio.run(engine8.on_presence_unknown({"previous": "present"}))
    clock8.advance(601)
    asyncio.run(engine8.on_person_appeared({"face_count": 1}))
    assert "person_appeared" in engine8.pending_events

    # Mas depois de um PERSON_LEFT de verdade, a volta conta.
    asyncio.run(engine7.on_person_left({"at": clock7.t}))
    clock7.advance(1200)
    asyncio.run(engine7.on_person_appeared({"face_count": 1}))
    assert "person_appeared" in engine7.pending_events

    # Tédio com alguém presente e silêncio longo.
    engine4, clock4 = make_engine(hour=15, catalog=catalog, llm=_none_llm)
    asyncio.run(engine4.on_person_appeared({}))
    engine4.pending_events.clear()
    engine4.drives.values.update({BOREDOM: 90, ENERGY: 70})
    picked = tick(engine4)
    assert picked.id == "tedio" or picked.id == "pensamento_curioso", picked

    # Cabeça quente (temperatura) com alguém presente.
    engine5, clock5 = make_engine(
        hour=15, catalog=catalog, sysinfo=lambda: (20.0, 91.0)
    )
    asyncio.run(engine5.on_person_appeared({}))
    engine5.pending_events.clear()
    assert tick(engine5).id == "cabeca_quente"
    # Não sabe que é máquina: sem graus nem números na fala.
    assert not any(ch.isdigit() for ch in engine5._speaker.calls[-1][1])
    assert "grau" not in engine5._speaker.calls[-1][1]

    # Sono à noite (22h) com energia baixa.
    engine6, clock6 = make_engine(hour=22, catalog=catalog)
    asyncio.run(engine6.on_person_appeared({}))
    engine6.pending_events.clear()
    engine6.drives.values[ENERGY] = 40
    assert tick(engine6).id == "sono_noite"


async def _none_llm(behavior):

    return None


def test_llm_behavior():

    from cosmo.cognition.response.response_generator import Reply

    async def good(behavior):
        return Reply("Ei, por que a lua segue a gente?", "curioso")

    item = b(
        "curioso",
        cost="llm",
        instruction="puxe assunto",
        templates=["reserva"],
        emotion="feliz",
    )

    engine, _ = make_engine(catalog=[item], llm=good)
    tick(engine)
    assert engine._speaker.calls == [
        ("curioso", "Ei, por que a lua segue a gente?", "curioso")
    ]

    # Só templates (LLM fora): usa a reserva.
    engine, _ = make_engine(catalog=[item], llm=_none_llm)
    tick(engine)
    assert engine._speaker.calls == [("curioso", "Reserva", "feliz")]

    # Sem reserva: não fala e tenta de novo mais tarde.
    bare = b("bare", cost="llm", instruction="x", templates=[], cooldown_s=3600)

    attempts = []

    async def boom(behavior):
        attempts.append(1)
        raise RuntimeError("rede caiu")

    engine, clock = make_engine(catalog=[bare], llm=boom)
    tick(engine)
    assert engine._speaker.calls == [] and len(attempts) == 1
    clock.advance(200)
    tick(engine)
    assert len(attempts) == 1
    clock.advance(150)
    tick(engine)
    assert len(attempts) == 2  # tentou de novo depois de llm_retry_seconds

    # generate_spontaneous: prompt do Cosmo, purpose próprio, tag -> emoção.
    from cosmo.cognition.response.response_generator import response_generator
    from cosmo.ai.llm.types import LLMResult

    class FakeRouter:
        supports_purpose = True

        def __init__(self, layer="remote"):
            self.layer = layer
            self.calls = []

        async def generate(self, messages, purpose="chat", max_tokens=None):
            self.calls.append((messages, purpose, max_tokens))
            return LLMResult(
                text="[curioso] Ei, você sabia que polvo tem três corações?",
                provider="fake",
                model="m",
                layer=self.layer,
                latency_ms=1,
            )

    router = FakeRouter()
    reply = asyncio.run(
        response_generator.generate_spontaneous("puxe assunto", llm_provider=router)
    )
    assert str(reply) == "Ei, você sabia que polvo tem três corações?"
    assert reply.emotion == "curioso"
    messages, purpose, max_tokens = router.calls[0]
    assert purpose == "proactive" and max_tokens == 160
    assert messages[0]["role"] == "system" and "Cosmo" in messages[0]["content"]
    assert messages[-1]["role"] == "user" and "puxe assunto" in messages[-1]["content"]

    assert (
        asyncio.run(
            response_generator.generate_spontaneous(
                "x", llm_provider=FakeRouter(layer="template")
            )
        )
        is None
    )


def test_mood_to_face():

    engine, _ = make_engine(catalog=[])

    engine.drives.values.update({ENERGY: 10, BOREDOM: 90})
    tick(engine)
    assert engine.mood == "sonolento"

    engine.drives.values.update({ENERGY: 70, BOREDOM: 90})
    tick(engine)
    assert engine.mood == "entediado"

    engine.drives.values.update({BOREDOM: 10})
    tick(engine)
    assert engine.mood is None

    # Reenvia o humor ao rosto a cada mood_resend_seconds.
    from cosmo.interfaces.face.face_controller import face_controller

    sent = []
    original = face_controller.set_mood
    face_controller.set_mood = sent.append

    try:
        engine.drives.values.update({ENERGY: 10})
        tick(engine)
        tick(engine)
        assert sent == ["sonolento"], sent
        engine.clock.advance(61)
        tick(engine)
        assert sent == ["sonolento", "sonolento"], sent
    finally:
        face_controller.set_mood = original

    from cosmo.interfaces.face.face_model import FaceModel

    model = FaceModel(now=0.0, rng=random.Random(1), hour_fn=lambda now: 14)
    model.set_mode("idle", 0.0)
    model.set_mood("entediado")
    pose = model.update(0.3)
    assert pose["lid_top"] > 0.02, pose

    model.set_mood("nada")
    assert model.mood is None


def test_real_speaker_opens_session():
    """Fala pelo TTSPipeline (falso) com sessão "behavior" e janela."""

    from cosmo.audio.tts import tts_pipeline as tts_module
    from cosmo.cognition.conversation.conversation_manager import conversation_manager
    from cosmo.cognition.conversation.follow_up import follow_up_manager

    calls = []

    async def fake_speak_response(text, follow_up=None, emotion=None):
        calls.append((text, follow_up, emotion, runtime_state.mode))

    original = tts_module.tts_pipeline.speak_response
    tts_module.tts_pipeline.speak_response = fake_speak_response

    conversation_manager.clear()

    try:

        async def scenario():

            engine, clock = make_engine(
                catalog=[b("oi", emotion="feliz"), b("ola", priority=5)]
            )
            engine._speaker = engine._speak

            picked = await engine.tick()
            assert picked.id == "oi"

            assert runtime_state.mode == runtime_state.SPEAKING
            assert conversation_session.current.trigger == "behavior"

            await engine._speech_task

            assert calls == [
                ("Fala oi", follow_up_manager, "feliz", runtime_state.SPEAKING)
            ]

            history = conversation_manager.get_history()
            assert history == [{"role": "assistant", "content": "Fala oi"}]

            # Enquanto fala, nada novo.
            assert await engine.tick() is None

            runtime_state.set_idle()
            assert conversation_session.current is None

            # Fala cancelada antes de o TTS assumir: não fica em speaking.
            async def never(text, follow_up=None, emotion=None):
                await asyncio.sleep(60)

            tts_module.tts_pipeline.speak_response = never
            clock.advance(600)
            assert (await engine.tick()) is not None
            assert runtime_state.mode == runtime_state.SPEAKING
            engine._speech_task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert runtime_state.mode == runtime_state.IDLE

            # Desligado (shutdown): não fala.
            engine.enabled = False
            clock.advance(600)
            assert await engine.tick() is None
            assert engine.last_block == "disabled"

        asyncio.run(scenario())

    finally:
        tts_module.tts_pipeline.speak_response = original
        conversation_manager.clear()
        runtime_state.set_idle()


def test_run_loop_saves_on_cancel():

    async def scenario():

        engine = BehaviorEngine(
            cfg=dict(CFG, tick_seconds=0.01, startup_grace_seconds=999),
            catalog=[b("a")],
            state_path=TMP / "loop.json",
            speaker=Speaker(),
            sysinfo=lambda: (None, None),
        )

        task = asyncio.create_task(engine.run())
        await asyncio.sleep(0.15)

        assert engine.last_tick_at is not None
        assert engine.last_block in ("startup", "quiet_hours"), engine.last_block

        task.cancel()

        try:
            await task
        except asyncio.CancelledError:
            pass

        assert (TMP / "loop.json").exists()

    asyncio.run(scenario())

    # Desligado: run() sai sem tick.
    off = BehaviorEngine(
        cfg=dict(CFG, enabled=False), catalog=[], state_path=TMP / "off.json"
    )
    asyncio.run(asyncio.wait_for(off.run(), 1))


def main():

    tests = [
        test_selection_and_no_repeat,
        test_cooldown,
        test_hourly_limit,
        test_quiet_hours,
        test_pause_and_resume,
        test_nothing_during_conversation,
        test_drives_up_and_down,
        test_persistence,
        test_catalog_and_vision_events,
        test_llm_behavior,
        test_mood_to_face,
        test_real_speaker_opens_session,
        test_run_loop_saves_on_cancel,
    ]

    for test in tests:
        test()
        print(f"[TEST] {test.__name__} ok")

    print(f"[TEST] BehaviorEngine validado com sucesso ({len(tests)} casos).")


if __name__ == "__main__":
    main()
