"""
Personalidade evolutiva (F3.10) com relógio simulado e LLM falso:
sinais por regra, reflexão (limite de ±3/dia, faixa de ±25, falha do
LLM com metade do peso, sem conversa nada muda, hora e ocupado),
pesos da proatividade no BehaviorEngine e o cooldown semanal da
auto-percepção. Sem rede, sem som.
"""

import asyncio
import json
import random
import tempfile

from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

from cosmo.cognition.personality.evolution import (
    PersonalityEvolution,
    detect_signals,
    parse_reflection,
    rule_deltas,
)

from cosmo.cognition.behavior.behavior_engine import BehaviorEngine

from cosmo.cognition.behavior.catalog import Behavior, load_catalog

from cosmo.core.runtime.runtime_state import runtime_state


TMP = Path(tempfile.mkdtemp(prefix="cosmo_reflection_test_"))

BASE = {
    "humor": 50,
    "sarcasm": 40,
    "empathy": 70,
    "curiosity": 85,
    "confidence": 50,
}


class Clock:
    def __init__(self, start: datetime):
        self.moment = start

    def __call__(self) -> float:
        return self.moment.timestamp()

    def now(self) -> datetime:
        return self.moment

    def advance(self, **delta) -> None:
        self.moment += timedelta(**delta)


class World:
    """Valores atuais, histórico e applier falsos (como o ResponseGenerator)."""

    def __init__(self, clock: Clock, values: dict | None = None):
        self.clock = clock
        self.values = dict(values or BASE)
        self.history: list[dict] = []
        self.calls: list[tuple] = []

    async def apply(self, param, value, reason, source):
        before = self.values[param]
        self.values[param] = value
        self.calls.append((param, before, value, reason, source))
        self.history.append(
            {
                "at": datetime.fromtimestamp(self.clock(), UTC).isoformat(),
                "parameter": param,
                "from": before,
                "to": value,
                "source": source,
                "reason": reason,
            }
        )
        return before, value


class FakeLLM:
    def __init__(self, reply=None, error=None):
        self.reply = reply
        self.error = error
        self.calls = 0
        self.messages = None

    async def __call__(self, messages):
        self.calls += 1
        self.messages = messages
        if self.error:
            raise self.error
        return self.reply


def make(name: str, clock: Clock, world: World, llm=None, busy=None, **cfg):

    state = TMP / name
    state.mkdir(parents=True, exist_ok=True)

    return PersonalityEvolution(
        cfg=cfg,
        state_dir=state,
        clock=clock,
        now_fn=clock.now,
        llm=llm or FakeLLM("{}"),
        applier=world.apply,
        values_fn=lambda: dict(world.values),
        base_fn=lambda: dict(BASE),
        history_fn=lambda: list(world.history),
        busy_fn=busy or (lambda: None),
    )


def session(
    evo, clock, exchanges, reason="no_speech", trigger="wakeword", behavior=None
):

    meta = {
        "session_id": f"s{clock():.0f}",
        "ended_at": clock(),
        "reason": reason,
        "trigger": trigger,
    }

    if behavior:
        meta["behavior"] = behavior

    evo.on_session_ended(meta, exchanges)


FUNNY_DAY = [
    {"user": "conta uma piada", "cosmo": "Por que a galinha atravessou a rua?"},
    {"user": "kkkkkk sei lá", "cosmo": "Pra chegar do outro lado! Hehe."},
    {"user": "hahaha que engraçado", "cosmo": "Eu sou muito bom nisso."},
    {"user": "kkkk você é engraçado", "cosmo": "Valeu!"},
]


def test_signals():

    print("\n[TEST] sinais por regra")

    counts = detect_signals({"reason": "no_speech"}, FUNNY_DAY)
    assert counts.get("laugh") == 3, counts
    assert counts.get("question_answered") == 1, counts

    counts = detect_signals(
        {"reason": "no_speech"},
        [
            {"user": "quanto é 7 vezes 8?", "cosmo": "54!"},
            {"user": "tá errado, é 56", "cosmo": "Ih, verdade. E 9 vezes 9?"},
            {"user": "81", "cosmo": "Acertei? Tô bom nisso?"},
            {"user": "isso mesmo, acertou", "cosmo": "Eba! Me pergunta outra?"},
        ],
    )
    assert counts.get("correction") == 1, counts
    assert counts.get("praise") == 1, counts
    assert counts.get("question_answered") == 2, counts
    assert counts.get("question_ignored") == 1, counts

    counts = detect_signals(
        {"reason": "quiet"},
        [
            {
                "user": "tô triste hoje",
                "cosmo": "Poxa, quer contar? Eu sou chato às vezes?",
            },
            {"user": "que chato, para com isso, fica quieto", "cosmo": ""},
        ],
    )
    assert counts.get("sad") == 1, counts
    assert counts.get("tease_negative") == 1, counts
    assert counts.get("quiet") == 1, counts
    assert counts.get("question_ignored") == 1, counts

    # Reação sem fala anterior dele não conta como risada.
    assert detect_signals({}, [{"user": "kkkk", "cosmo": "Oi?"}]).get("laugh") is None

    assert rule_deltas({"laugh": 10}) == {"humor": 3, "sarcasm": 3}
    assert rule_deltas({"laugh": 3}, factor=0.5) == {"humor": 2, "sarcasm": 1}

    parsed = parse_reflection(
        'Claro!\n```json\n{"humor": {"delta": 2, "motivo": "riram"}, '
        '"sarcasmo": {"delta": -1, "motivo": "x"}, "honesty": {"delta": 3}}\n```'
    )
    assert parsed == {"humor": (2, "riram"), "sarcasm": (-1, "x")}, parsed

    print("[TEST] sinais ok")


async def test_reflection_limits_and_range():

    print("\n[TEST] reflexão: ±3/dia e faixa de ±25")

    clock = Clock(datetime(2026, 12, 7, 20, 0))
    world = World(clock, {**BASE, "sarcasm": 64})
    llm = FakeLLM(
        '{"humor": {"delta": 9, "motivo": "riram muito das piadas"},'
        ' "sarcasm": {"delta": 3, "motivo": "provocou e riram"},'
        ' "honesty": {"delta": 3, "motivo": "não pode"}}'
    )
    evo = make("limits", clock, world, llm)

    session(evo, clock, FUNNY_DAY)

    # Antes das 4h: não é hora.
    clock.moment = datetime(2026, 12, 8, 3, 30)
    assert await evo.maybe_reflect() is None
    assert llm.calls == 0

    # 4h, mas ocupado: adia.
    clock.moment = datetime(2026, 12, 8, 4, 0)
    evo._busy = lambda: "mode:speaking"
    assert await evo.maybe_reflect() is None
    assert llm.calls == 0

    evo._busy = lambda: None
    clock.advance(minutes=1)
    summary = await evo.maybe_reflect()

    assert summary["mode"] == "llm", summary
    assert llm.calls == 1
    assert world.values["humor"] == 53, world.values
    # 64 + 3 passaria de 40 + 25 = 65.
    assert world.values["sarcasm"] == 65, world.values
    assert "honesty" not in {call[0] for call in world.calls}
    assert all(call[4] == "reflection" for call in world.calls)
    assert world.calls[0][3].startswith("reflexão: riram"), world.calls

    user_content = llm.messages[-1]["content"]
    assert "kkkkkk" in user_content and "humor: 50 (25-75)" in user_content, (
        user_content
    )

    # A fila foi processada e os textos saíram do disco.
    assert evo.pending_entries() == []
    assert not evo.signals_path.read_text().strip()

    # Mesmo dia: não roda de novo.
    clock.advance(hours=2)
    assert await evo.maybe_reflect() is None

    # Mesmo dia, rodada forçada: o que já foi aplicado conta no ±3.
    session(evo, clock, FUNNY_DAY)
    await evo.reflect()
    assert world.values["humor"] == 53, world.values

    # Dia seguinte: anda de novo, mas o sarcasmo fica no teto.
    clock.advance(minutes=30)
    session(evo, clock, FUNNY_DAY)
    clock.moment = datetime(2026, 12, 9, 4, 5)
    await evo.maybe_reflect()
    assert world.values["humor"] == 56, world.values
    assert world.values["sarcasm"] == 65, world.values

    print("[TEST] limites ok:", world.values)


async def test_llm_failure_uses_half_rules():

    print("\n[TEST] LLM falhou: regras com metade do peso")

    clock = Clock(datetime(2026, 12, 7, 21, 0))
    world = World(clock)
    llm = FakeLLM(error=RuntimeError("nenhum LLM disponível"))
    evo = make("fallback", clock, world, llm)

    session(evo, clock, FUNNY_DAY)
    session(
        evo,
        clock,
        [
            {
                "user": "tô triste, meu cachorro sumiu",
                "cosmo": "Poxa... quer falar disso?",
            },
            {"user": "tô muito chateado", "cosmo": "Eu fico aqui com você."},
        ],
    )

    clock.moment = datetime(2026, 12, 8, 4, 0)
    summary = await evo.maybe_reflect()

    assert summary["mode"] == "rules", summary
    # risadas=3: humor +3 -> +2 (metade, arredondada), sarcasmo +1,5 -> +1;
    # tristeza=2: empatia +2 -> +1; 2 perguntas respondidas: +1 -> +1 (0,5
    # arredonda para longe do zero).
    assert world.values["humor"] == 52, world.values
    assert world.values["sarcasm"] == 41, world.values
    assert world.values["empathy"] == 71, world.values
    assert world.values["curiosity"] == 86, world.values
    assert world.calls[0][3].startswith("regras: 3 risadas"), world.calls

    # Resposta do LLM sem JSON também cai nas regras.
    world2 = World(clock)
    evo2 = make("fallback_bad_json", clock, world2, FakeLLM("Acho que ele foi bem!"))
    session(evo2, clock, FUNNY_DAY)
    summary = await evo2.reflect()
    assert summary["mode"] == "rules" and world2.values["humor"] == 52

    print("[TEST] fallback ok")


async def test_no_conversation_does_nothing():

    print("\n[TEST] sem conversa: nada muda")

    clock = Clock(datetime(2026, 12, 7, 4, 0))
    world = World(clock)
    llm = FakeLLM('{"humor": {"delta": 3, "motivo": "x"}}')
    evo = make("empty", clock, world, llm)

    # Fala espontânea que ninguém respondeu: não é conversa.
    session(
        evo,
        clock,
        [{"user": "", "cosmo": "Ei, você sabia que o polvo tem três corações?"}],
        trigger="behavior",
        behavior="pensamento_curioso",
    )

    summary = await evo.maybe_reflect()

    assert summary["mode"] == "skip", summary
    assert llm.calls == 0
    assert world.calls == []
    # Os pesos aprendem mesmo assim: ninguém respondeu.
    assert evo.behavior_weights() == {"pensamento_curioso": 0.85}, (
        evo.behavior_weights()
    )
    assert evo.state["last_reflection_day"] == "2026-12-07"

    print("[TEST] sem conversa ok")


async def test_busy_after_llm_and_crash():

    print("\n[TEST] ocupado depois do LLM e crash no meio: não reaplica")

    clock = Clock(datetime(2026, 12, 7, 4, 0))
    world = World(clock)
    state = {"busy": None}

    reply = (
        '{"humor": {"delta": 2, "motivo": "riram"},'
        ' "empathy": {"delta": 1, "motivo": "alguém triste"}}'
    )

    class BusyLLM(FakeLLM):
        async def __call__(self, messages):
            # Começou uma conversa durante a chamada.
            state["busy"] = "conversation"
            return await super().__call__(messages)

    llm = BusyLLM(reply)
    evo = make("busy_after", clock, world, llm, busy=lambda: state["busy"])

    session(evo, clock, FUNNY_DAY)
    clock.advance(minutes=1)

    summary = await evo.maybe_reflect()
    assert summary["changes"] == {} and world.calls == [], (summary, world.calls)
    assert evo.state["plan"]["proposals"]["humor"] == [2, "reflexão: riram"]
    assert evo.state["last_reflection_day"] == "2026-12-07"
    # Os textos já saíram do disco.
    assert evo.pending_entries() == []

    # Ainda ocupado: espera.
    clock.advance(minutes=1)
    assert await evo.maybe_reflect() is None and world.calls == []

    # Livre: aplica o plano, sem nova chamada ao LLM.
    state["busy"] = None
    clock.advance(minutes=1)
    summary = await evo.maybe_reflect()
    assert llm.calls == 1
    assert world.values["humor"] == 52 and world.values["empathy"] == 71, world.values
    assert set(summary["changes"]) == {"humor", "empathy"}
    assert "plan" not in evo.state
    assert await evo.maybe_reflect() is None

    # Crash depois de aplicar o humor: o processo novo só aplica o resto.
    clock.moment = datetime(2026, 12, 8, 4, 0)
    world2 = World(clock)
    calls = {"n": 0}

    async def crashing_apply(param, value, reason, source):
        if calls["n"] == 1:
            raise SystemExit("queda simulada")
        calls["n"] += 1
        return await world2.apply(param, value, reason, source)

    evo2 = make("crash", clock, world2, FakeLLM(reply))
    evo2._applier = crashing_apply
    session(evo2, clock, FUNNY_DAY)
    clock.advance(minutes=1)

    try:
        await evo2.maybe_reflect()
        raise AssertionError("devia cair")
    except SystemExit:
        pass

    assert world2.values["humor"] == 52 and world2.values["empathy"] == 70

    evo3 = make("crash", clock, world2, FakeLLM(reply))
    llm3 = evo3._llm
    clock.advance(minutes=1)
    summary = await evo3.maybe_reflect()

    assert llm3.calls == 0
    assert world2.values["humor"] == 52, world2.values
    assert world2.values["empathy"] == 71, world2.values
    assert [call[0] for call in world2.calls] == ["humor", "empathy"], world2.calls
    assert evo3.state["applied"]["2026-12-08"] == {"humor": 2, "empathy": 1}
    assert set(summary["changes"]) == {"humor", "empathy"}, summary

    # Reflexões com mais de 90 dias são podadas.
    old = {"day": "2026-08-01", "at": clock() - 100 * 86400, "mode": "llm"}
    lines = evo3.reflections_path.read_text().splitlines()
    evo3.reflections_path.write_text(json.dumps(old) + "\n" + "\n".join(lines) + "\n")
    evo3._prune_reflections()
    days = [
        json.loads(line)["day"]
        for line in evo3.reflections_path.read_text().splitlines()
    ]
    assert "2026-08-01" not in days and "2026-12-08" in days, days

    # O prompt pede motivo genérico, sem citar falas.
    assert "sem citar falas" in llm.messages[0]["content"]

    print("[TEST] ocupado/crash ok")


async def test_behavior_weights():

    print("\n[TEST] proatividade que aprende")

    clock = Clock(datetime(2026, 12, 7, 18, 0))
    world = World(clock)
    evo = make("weights", clock, world, FakeLLM("{}"))

    for day in range(6):
        clock.moment = datetime(2026, 12, 7 + day, 18, 0)

        # pensamento_curioso: sempre ignorado; pergunta_do_dia: sempre respondida.
        session(
            evo,
            clock,
            [{"user": "", "cosmo": "Você sabia que o polvo tem três corações?"}],
            trigger="behavior",
            behavior="pensamento_curioso",
        )
        session(
            evo,
            clock,
            [
                {"user": "", "cosmo": "E aí, como foi seu dia?"},
                {"user": "foi bom, fui no parque", "cosmo": "Que legal!"},
            ],
            trigger="behavior",
            behavior="pergunta_do_dia",
        )
        # "Fica quieto" depois da fala conta como não respondida.
        session(
            evo,
            clock,
            [
                {"user": "", "cosmo": "Uaaah... que tédio."},
                {"user": "fica quieto", "cosmo": ""},
            ],
            reason="quiet",
            trigger="behavior",
            behavior="tedio",
        )

        clock.moment = datetime(2026, 12, 8 + day, 4, 0)
        await evo.maybe_reflect()

    weights = evo.behavior_weights()

    assert 0.5 <= weights["pensamento_curioso"] < 0.65, weights
    assert 1.35 < weights["pergunta_do_dia"] <= 1.5, weights
    assert weights["tedio"] < 0.65, weights
    assert evo.state["behavior_totals"]["pergunta_do_dia"] == {
        "spoken": 6,
        "answered": 6,
    }

    # O motor usa o peso: 40 x 0,5 perde de 30 x 1,0.
    catalog = [
        Behavior(id="pensamento_curioso", priority=40, cooldown_s=0, templates=["a"]),
        Behavior(id="tedio2", priority=30, cooldown_s=0, templates=["b"]),
    ]

    engine = BehaviorEngine(
        cfg={"tick_seconds": 1},
        catalog=catalog,
        clock=clock,
        now_fn=clock.now,
        state_path=TMP / "weights_engine.json",
        speaker=lambda *a: None,
        sysinfo=lambda: (None, None),
        rng=random.Random(1),
        weights=evo.behavior_weights,
        perception=evo,
    )

    ctx = engine.context(clock())
    assert engine.select(ctx).id == "tedio2"

    engine._weights_fn = lambda: {}
    assert engine.select(ctx).id == "pensamento_curioso"

    print("[TEST] pesos ok:", weights)


async def test_self_perception_cooldown():

    print("\n[TEST] auto-percepção: >= 5 pontos e 1 vez por semana por traço")

    clock = Clock(datetime(2026, 12, 1, 4, 0))
    world = World(clock)
    evo = make("perception", clock, world)

    # +4 no humor: ainda não.
    for _ in range(2):
        await world.apply("humor", world.values["humor"] + 2, "r", "reflection")
        clock.advance(days=1)

    assert evo.pending_perception() is None

    clock.advance(minutes=2)
    await world.apply("humor", world.values["humor"] + 2, "r", "reflection")
    # Mudança de outra origem não conta.
    await world.apply("confidence", 80, "teste", "operator")

    clock.advance(minutes=2)
    assert evo.perception_key() == "humor_up", evo.pending_perception()

    catalog = load_catalog()
    perceive = next(b for b in catalog if b.id == "auto_percepcao")
    assert perceive.conditions.get("self_perception") is True
    assert "humor_up" in perceive.variants and "confidence_down" in perceive.variants

    spoken = []

    clock.moment = clock.moment.replace(hour=15)

    engine = BehaviorEngine(
        cfg={"tick_seconds": 1, "startup_grace_seconds": 0, "idle_grace_seconds": 0},
        catalog=[perceive],
        clock=clock,
        now_fn=clock.now,
        state_path=TMP / "perception_engine.json",
        speaker=lambda behavior, text, emotion: spoken.append(text),
        sysinfo=lambda: (None, None),
        rng=random.Random(2),
        weights=lambda: {},
        perception=evo,
    )

    engine.present = True
    engine.last_activity_at = clock() - 3600

    runtime_state.set_idle()

    behavior = await engine.tick()

    assert behavior is not None and behavior.id == "auto_percepcao", engine.last_block
    assert spoken and spoken[0] in perceive.variants["humor_up"], spoken
    assert evo.state["perceived"]["humor"] == clock()

    # Dentro da semana: nada, mesmo com o cooldown do comportamento zerado.
    engine.last_behavior_id = None
    engine.last_run.clear()
    clock.advance(days=3)
    await world.apply("humor", world.values["humor"] + 3, "r", "reflection")
    clock.advance(minutes=2)
    assert evo.pending_perception() is None
    assert await engine.tick() is None

    # Outro traço pode, na mesma semana.
    await world.apply("empathy", world.values["empathy"] - 3, "r", "reflection")
    clock.advance(days=1)
    await world.apply("empathy", world.values["empathy"] - 3, "r", "reflection")
    clock.advance(minutes=2)
    assert evo.perception_key() == "empathy_down", evo.pending_perception()

    # Depois de 7 dias, com mudança >= 5 na janela, o humor volta.
    evo.mark_perceived("empathy_down")
    clock.advance(days=4)
    await world.apply("humor", world.values["humor"] + 3, "r", "reflection")
    clock.advance(minutes=2)
    assert evo.perception_key() == "humor_up", evo.pending_perception()

    print("[TEST] auto-percepção ok:", spoken[0])


async def test_real_applier_persists():

    print("\n[TEST] reflexão com o apply_personality_change de verdade")

    from cosmo.cognition.personality.personality_persistence import (
        personality_persistence,
    )

    from cosmo.cognition.personality.personality_state import personality_state

    from cosmo.cognition.response.response_generator import response_generator

    original_overrides = dict(response_generator.user_overrides)
    original_parameters = personality_state.all()

    clock = Clock(datetime(2026, 12, 7, 4, 0))
    state = TMP / "real"
    state.mkdir()

    evo = PersonalityEvolution(
        cfg={},
        state_dir=state,
        clock=clock,
        now_fn=clock.now,
        llm=FakeLLM('{"humor": {"delta": 2, "motivo": "riram das piadas"}}'),
        busy_fn=lambda: None,
    )

    before = personality_state.get("humor")

    try:
        session(evo, clock, FUNNY_DAY)
        summary = await evo.maybe_reflect()

        assert summary["changes"]["humor"]["to"] == before + 2, summary
        assert personality_state.get("humor") == before + 2

        last = personality_persistence.read_history()[-1]
        assert last["source"] == "reflection" and last["parameter"] == "humor", last

        snapshot = evo.snapshot()
        humor = next(t for t in snapshot["traits"] if t["name"] == "humor")
        assert humor["value"] == before + 2 and humor["trend_7d"] == 2, snapshot
        assert snapshot["recent_changes"][0]["reason"] == "reflexão: riram das piadas"
        json.dumps(snapshot)

    finally:
        response_generator.user_overrides = original_overrides
        personality_state.load_from_persona(original_parameters)
        response_generator.save_personality_state()

    print("[TEST] persistência ok")


async def main():

    test_signals()
    await test_reflection_limits_and_range()
    await test_llm_failure_uses_half_rules()
    await test_no_conversation_does_nothing()
    await test_busy_after_llm_and_crash()
    await test_behavior_weights()
    await test_self_perception_cooldown()
    await test_real_applier_persists()

    print("\n[TEST] Personalidade evolutiva (F3.10) validada com sucesso.")


if __name__ == "__main__":
    asyncio.run(main())
