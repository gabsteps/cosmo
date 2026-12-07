"""
F4.5: percepção sonora com áudio sintético (sem microfone, sem som):
- barulho súbito e impulsivo -> SOUND_LOUD, com cooldown e rearme;
  grito/vogal alta (crista baixa) e barulho longo não;
- música sintética (notas + acorde) -> MUSIC_PLAYING true e, depois do
  fim, false; "fala" sintética (sílabas com pausas) não;
- silêncio longo -> LONG_SILENCE true/false; um estalo solto não quebra;
- pista de presença só com a câmera em "unknown", com cooldown;
- monitor: só analisa em idle e 2 s depois de outro modo; inscrição
  fechada fora do idle; evento no bus; resumo por minuto no log;
- BehaviorEngine: barulho -> "barulho"; música -> "musica"; pista no
  escuro -> "alguem_no_escuro" (e nada com a câmera enxergando);
  silêncio longo sobe o tédio mais rápido;
- CPU por chunk.
"""

import asyncio
import time

import numpy as np

from cosmo.audio.input.highpass_filter import HighpassFilter, rms, to_int16_bytes

from cosmo.audio.perception.sound_monitor import (
    EVENT_HINT,
    EVENT_LOUD,
    EVENT_MUSIC,
    EVENT_SILENCE,
    SoundAnalyzer,
    SoundMonitor,
)

from cosmo.cognition.behavior.catalog import load_catalog

from cosmo.cognition.behavior.drives import BOREDOM

from cosmo.core.logger.logger_manager import logger

from cosmo.tests.test_behavior_engine import make_engine, tick

from cosmo.tests.test_microphone_stream import LogCapture


SR = 16000
CH = 2048
FLOOR = 120.0

rng = np.random.default_rng(7)


def silence(seconds):

    return np.zeros(int(seconds * SR))


def bang(peak=20000.0, tau=0.03):

    n = int(0.5 * SR)

    return rng.normal(0, 1, n) * np.exp(-np.arange(n) / (tau * SR)) * peak / 3


def vowel(seconds, level, f0=300.0):

    t = np.arange(int(seconds * SR)) / SR

    x = sum(np.sin(2 * np.pi * f0 * h * t) / h for h in range(1, 8))

    x *= np.minimum(1, np.minimum(t, seconds - t) / 0.03)

    return x / np.sqrt(np.mean(x**2)) * level


def music(seconds, level=1500.0):

    t = np.arange(int(seconds * SR)) / SR
    x = np.zeros_like(t)
    notes = [196, 220, 247, 262, 294, 330, 349, 392, 440]
    step = 0.3
    r = np.random.default_rng(3)

    for k in range(int(seconds / step)):
        s = int(k * step * SR)
        e = min(len(t), s + int(2 * step * SR))
        tt = t[s:e] - t[s]
        f = notes[r.integers(len(notes))]
        x[s:e] += sum(np.sin(2 * np.pi * f * h * tt) / h for h in range(1, 6)) * np.exp(
            -tt * 3
        )

    for f in (131, 165, 196):
        x += 0.4 * np.sin(2 * np.pi * f * t)

    return x / np.sqrt(np.mean(x**2)) * level


def speechlike(seconds, level=1500.0):

    # Sílabas de 100-250 ms com tom e "formante" variando e pausas de
    # 50-300 ms (cadência de fala).
    r = np.random.default_rng(5)
    out = []
    total = 0

    while total < seconds * SR:
        n = int(r.uniform(0.1, 0.25) * SR)
        t = np.arange(n) / SR
        f0 = r.uniform(110, 260)
        formant = r.uniform(400, 2500)
        x = sum(
            np.sin(2 * np.pi * f0 * h * t)
            * np.exp(-(((f0 * h - formant) / 600.0) ** 2))
            for h in range(1, 25)
        )
        x *= np.hanning(n)
        gap = np.zeros(int(r.uniform(0.05, 0.3) * SR))
        out += [x, gap]
        total += n + len(gap)

    x = np.concatenate(out)[: int(seconds * SR)]
    active = x[np.abs(x) > 1e-3]

    return x / np.sqrt(np.mean(active**2)) * level


class FakeVAD:
    def __init__(self, ratio=1.0):
        self.ratio = ratio

    def speech_ratio(self, pcm):
        return self.ratio


def feed(analyzer, x, start=0.0, noise=110.0):
    """Passa x (float) pelo passa-alta em chunks; devolve [(t, ev, data)]."""

    x = x + rng.normal(0, noise, len(x))
    hp = HighpassFilter(120, SR, CH, 4)
    events = []

    for i in range(0, len(x) - CH + 1, CH):
        f = hp.process(x[i : i + CH])
        now = start + i / SR

        for name, data in analyzer.process(to_int16_bytes(f), rms(f), now, FLOOR):
            events.append((round(now, 2), name, data))

    return events


def feed_mic(analyzer, x, start=0.0, noise=110.0, mic=None):
    """
    Como feed, mas com o ruído de fundo do microfone de verdade
    (MicrophoneStream: p20 do RMS filtrado dos últimos ~10 s, ~1x/s),
    que sobe até o nível da música/TV.
    """

    import collections

    mic = (
        mic
        if mic is not None
        else {"window": collections.deque(maxlen=78), "floor": None, "n": 0}
    )
    x = x + rng.normal(0, noise, len(x))
    hp = HighpassFilter(120, SR, CH, 4)
    events = []

    for i in range(0, len(x) - CH + 1, CH):
        f = hp.process(x[i : i + CH])
        level = rms(f)
        mic["window"].append(level)
        mic["n"] += 1

        if mic["n"] % 8 == 0:
            mic["floor"] = float(np.percentile(list(mic["window"]), 20))

        now = start + i / SR

        for name, data in analyzer.process(to_int16_bytes(f), level, now, mic["floor"]):
            events.append((round(now, 2), name, data))

    return events, mic


def names(events):

    return [name for _, name, _ in events]


def test_loud():

    a = SoundAnalyzer({}, SR, CH)
    a.presence_unknown = False

    events = feed(a, np.concatenate([silence(2), bang(), silence(2)]))

    print(
        f"[TEST] porta: {[(t, n, d.get('peak_rms'), d.get('crest'), d.get('flatness')) for t, n, d in events]}"
    )

    assert names(events) == [EVENT_LOUD], events

    # Cooldown de 30 s: outro barulho 4 s depois não sai.
    events = feed(a, np.concatenate([bang(), silence(2)]), start=4.5)

    assert names(events) == [], events

    # Depois do cooldown, sai de novo.
    events = feed(a, np.concatenate([bang(15000, 0.05), silence(2)]), start=40.0)

    assert names(events) == [EVENT_LOUD], events

    # Grito/vogal alta (crista ~3) e barulho longo (2 s) não são batida.
    b = SoundAnalyzer({}, SR, CH)
    b.presence_unknown = False

    events = feed(b, np.concatenate([silence(2), vowel(0.35, 8000), silence(2)]))
    events += feed(
        b,
        np.concatenate([silence(2), rng.normal(0, 4000, 2 * SR), silence(2)]),
        start=100,
    )

    print(f"[TEST] grito e barulho longo: {names(events)} contagens={dict(b.counts)}")

    assert names(events) == [], events


def test_music_and_speech():

    a = SoundAnalyzer({}, SR, CH)
    a.presence_unknown = False

    events = feed(a, np.concatenate([silence(2), music(35), silence(20)]))

    print(
        f"[TEST] música: {[(t, n, d.get('playing')) for t, n, d in events]} {a.last_music_features}"
    )

    music_events = [(t, d["playing"]) for t, n, d in events if n == EVENT_MUSIC]

    assert [p for _, p in music_events] == [True, False], events
    assert 14 <= music_events[0][0] <= 20, music_events
    assert music_events[1][0] > 37, music_events

    s = SoundAnalyzer({}, SR, CH)
    s.presence_unknown = False

    events = feed(s, np.concatenate([silence(2), speechlike(60), silence(5)]))

    print(f"[TEST] fala sintética: {names(events)} {s.last_music_features}")

    # Nem música nem batida (sílabas começam do silêncio, mas são
    # harmônicas: planura baixa).
    assert names(events) == [], events


def test_adaptive_floor():

    # Com o piso do microfone (que sobe com a música), o piso próprio do
    # analisador segura: a música é detectada e o silêncio longo não sai.
    a = SoundAnalyzer({"long_silence_seconds": 20.0}, SR, CH)

    # 10 s de sala quieta (< long_silence 20 s) e 60 s de música.
    quiet, mic = feed_mic(a, silence(10))
    playing, mic = feed_mic(a, music(60), start=10, mic=mic)

    events = quiet + playing
    music_events = [(t, d["playing"]) for t, n, d in events if n == EVENT_MUSIC]

    print(
        f"[TEST] piso adaptativo: mic {mic['floor']:.0f}, próprio "
        f"{a.floor(mic['floor']):.0f}; eventos {[(t, n) for t, n, _ in events]}"
    )

    assert mic["floor"] > 500, mic["floor"]
    assert a.floor(mic["floor"]) < 200, a.floor(mic["floor"])
    assert music_events and music_events[0][1] is True, events
    assert EVENT_SILENCE not in names(events), events

    # Ventilador novo (ruído contínuo, sem música) por toda a janela: o
    # piso reaprende e o ventilador vira fundo.
    b = SoundAnalyzer({"floor_window_seconds": 20.0}, SR, CH)

    feed_mic(b, silence(10))
    feed_mic(b, rng.normal(0, 600, 40 * SR), start=10)

    print(f"[TEST] ventilador: piso próprio {b.floor():.0f}")

    assert b.floor() > 400, b.floor()

    # Sem câmera, nada de "escuro".
    assert SoundAnalyzer({}, SR, CH).presence_unknown is False
    assert SoundMonitor._camera_dark() is False


def test_long_silence():

    a = SoundAnalyzer({"long_silence_seconds": 5.0}, SR, CH)
    a.presence_unknown = False

    # Estalo solto no meio não quebra o silêncio.
    click = np.zeros(int(0.3 * SR))
    click[100:400] = 3000 * np.sin(np.arange(300) * 0.8)

    events = feed(a, np.concatenate([silence(3), click, silence(4)]))

    assert names(events) == [EVENT_SILENCE], events
    assert events[0][2]["active"] is True

    events = feed(a, np.concatenate([vowel(1.0, 1500), silence(1)]), start=10)

    print(f"[TEST] silêncio longo: fim -> {events}")

    assert names(events) == [EVENT_SILENCE] and events[0][2]["active"] is False


def test_presence_hint():

    a = SoundAnalyzer({}, SR, CH, vad=FakeVAD(1.0))
    a.presence_unknown = True

    events = feed(a, np.concatenate([silence(1), vowel(2.0, 1500), silence(1)]))

    hints = [d["kind"] for _, n, d in events if n == EVENT_HINT]

    # Cooldown de 60 s: uma pista só.
    assert hints == ["voz"], events

    b = SoundAnalyzer({}, SR, CH, vad=FakeVAD(1.0))
    b.presence_unknown = False

    events = feed(b, np.concatenate([silence(1), vowel(2.0, 1500), silence(1)]))

    assert EVENT_HINT not in names(events), events

    # Barulho no escuro também é pista.
    c = SoundAnalyzer({}, SR, CH, vad=FakeVAD(0.0))
    c.presence_unknown = True

    events = feed(c, np.concatenate([silence(2), bang(), silence(1)]))

    assert names(events) == [EVENT_LOUD, EVENT_HINT], events

    print("[TEST] pista de presença só no escuro, com cooldown")


class FakeRuntime:
    IDLE = "idle"

    def __init__(self):
        self.mode = "idle"


class FakeChunk:
    def __init__(self, filtered, level):

        self.filtered = filtered
        self.raw = filtered
        self.rms_filtered = level
        self.captured_at = 0.0


class FakeSubscription:
    def __init__(self, mic):

        self.mic = mic
        self.closed = False

    async def read(self, timeout=None):

        await asyncio.sleep(0)

        if not self.mic.chunks:
            return None

        self.mic.clock.t += CH / SR

        return self.mic.chunks.pop(0)

    def close(self):

        self.closed = True


class FakeMic:
    noise_floor = FLOOR

    def __init__(self, clock):

        self.clock = clock
        self.chunks = []
        self.subscriptions = []

    def subscribe(self, name, **kw):

        sub = FakeSubscription(self)
        self.subscriptions.append(sub)

        return sub


class FakeBus:
    def __init__(self):
        self.emitted = []

    async def emit(self, name, data=None, **kw):
        self.emitted.append((name, data))

    def subscribe(self, name, handler):
        pass


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def chunks_of(x):

    hp = HighpassFilter(120, SR, CH, 4)
    x = x + rng.normal(0, 110, len(x))
    out = []

    for i in range(0, len(x) - CH + 1, CH):
        f = hp.process(x[i : i + CH])
        out.append(FakeChunk(to_int16_bytes(f), rms(f)))

    return out


async def test_monitor_gating():

    clock = Clock()
    mic = FakeMic(clock)
    runtime = FakeRuntime()
    bus = FakeBus()

    monitor = SoundMonitor(
        cfg={"summary_interval_seconds": 60},
        microphone=mic,
        runtime=runtime,
        bus=bus,
        clock=clock,
    )

    monitor.analyzer = SoundAnalyzer(monitor.cfg, SR, CH)
    monitor.analyzer.presence_unknown = False
    monitor._summary_at = clock.t

    # Falando (TTS): nada de inscrição nem análise.
    runtime.mode = "speaking"

    for _ in range(5):
        await monitor.step()

    assert not mic.subscriptions and monitor._analyzed == 0

    # Voltou ao idle: os primeiros 2 s são ignorados (eco do TTS), mesmo
    # com uma batida logo no começo.
    runtime.mode = "idle"
    mic.chunks = chunks_of(np.concatenate([bang(), silence(3), bang(), silence(1)]))

    while mic.chunks:
        await monitor.step()

    emitted = [name for name, _ in bus.emitted]

    print(f"[TEST] monitor: emitidos={emitted}, analisados={monitor._analyzed}")

    assert emitted == ["sound_loud"], emitted
    assert monitor._analyzed > 0

    # Saiu do idle: inscrição fechada.
    runtime.mode = "listening"

    await monitor.step()

    assert mic.subscriptions[0].closed and monitor._subscription is None

    # Resumo por minuto.
    handler = LogCapture()
    logger.addHandler(handler)

    try:
        clock.t += 61

        await monitor.step()

    finally:
        logger.removeHandler(handler)

    summaries = [m for _, m in handler.records if m.startswith("Som (último min)")]

    print(f"[TEST] resumo: {summaries}")

    assert len(summaries) == 1 and "sound_loud=1" in summaries[0], summaries


def test_behaviors():

    catalog = [
        b for b in load_catalog() if b.id in ("barulho", "musica", "alguem_no_escuro")
    ]

    assert len(catalog) == 3, [b.id for b in catalog]

    async def fake_llm(behavior):
        return "Ei, que música legal!"

    engine, clock = make_engine(hour=15, catalog=catalog, llm=fake_llm)
    engine.present = False

    asyncio.run(engine.on_sound_loud({"peak_rms": 2300}))

    assert tick(engine).id == "barulho"

    clock.advance(200)

    asyncio.run(engine.on_music({"playing": True}))

    behavior = tick(engine)

    assert behavior is not None and behavior.id == "musica", behavior
    assert engine._speaker.calls[-1][1] == "Ei, que música legal!"

    # Pista de presença: só no escuro (presença unknown).
    engine2, clock2 = make_engine(hour=15, catalog=catalog)
    engine2.present = False

    asyncio.run(engine2.on_presence_hint({"kind": "voz"}))

    assert tick(engine2) is None

    asyncio.run(engine2.on_presence_unknown({}))
    asyncio.run(engine2.on_presence_hint({"kind": "voz"}))

    assert tick(engine2).id == "alguem_no_escuro"
    assert engine2.present is None

    # Conversa (modo ativo) descarta barulho e pista pendentes.
    engine5, _ = make_engine(hour=15, catalog=catalog)
    asyncio.run(engine5.on_presence_unknown({}))
    asyncio.run(engine5.on_sound_loud({}))
    asyncio.run(engine5.on_presence_hint({"kind": "voz"}))
    engine5.on_mode("listening")

    assert "sound_loud" not in engine5.pending_events
    assert "presence_hint" not in engine5.pending_events

    # +10 de curiosidade por barulho no máximo 1x a cada 10 min.
    engine6, clock6 = make_engine(hour=15, catalog=[])
    engine6.drives.values["curiosity"] = 30
    asyncio.run(engine6.on_sound_loud({}))
    clock6.advance(60)
    asyncio.run(engine6.on_sound_loud({}))

    assert engine6.drives.get("curiosity") == 40, engine6.drives.get("curiosity")

    clock6.advance(600)
    asyncio.run(engine6.on_sound_loud({}))

    assert engine6.drives.get("curiosity") == 50

    # Horário silencioso bloqueia.
    engine3, _ = make_engine(hour=2, catalog=catalog)
    asyncio.run(engine3.on_sound_loud({}))

    assert tick(engine3) is None

    # "Fica quieto" bloqueia.
    engine4, _ = make_engine(hour=15, catalog=catalog)
    engine4.pause()
    asyncio.run(engine4.on_sound_loud({}))

    assert tick(engine4) is None

    print(
        "[TEST] comportamentos: barulho, música, escuro; silêncio e pausa respeitados"
    )


def test_room_silence_boredom():

    quiet, qclock = make_engine(hour=15, catalog=[])
    normal, nclock = make_engine(hour=15, catalog=[])

    for engine in (quiet, normal):
        engine.drives.values[BOREDOM] = 20

    asyncio.run(quiet.on_long_silence({"active": True}))

    tick(quiet)
    tick(normal)

    for _ in range(20):
        qclock.advance(60)
        nclock.advance(60)
        tick(quiet)
        tick(normal)

    q = quiet.drives.get(BOREDOM)
    n = normal.drives.get(BOREDOM)

    print(f"[TEST] tédio em 20 min: sala em silêncio {q:.1f} x normal {n:.1f}")

    assert q > n + 10, (q, n)

    asyncio.run(quiet.on_long_silence({"active": False}))

    assert quiet.room_silent is False


def test_cpu():

    a = SoundAnalyzer({}, SR, CH, vad=None)
    a.presence_unknown = False

    x = music(30) + rng.normal(0, 110, 30 * SR)
    chunks = [to_int16_bytes(x[i : i + CH]) for i in range(0, len(x) - CH + 1, CH)]
    levels = [
        float(np.sqrt(np.mean(x[i : i + CH] ** 2)))
        for i in range(0, len(x) - CH + 1, CH)
    ]

    started = time.process_time()

    for index, pcm in enumerate(chunks):
        a.process(pcm, levels[index], index * CH / SR, FLOOR)

    per_chunk = (time.process_time() - started) / len(chunks)

    print(
        f"[TEST] CPU: {per_chunk * 1000:.2f} ms por chunk de 128 ms "
        f"= {per_chunk / (CH / SR):.1%} de um núcleo"
    )

    assert per_chunk < 0.005, per_chunk


def main():

    test_loud()
    test_music_and_speech()
    test_adaptive_floor()
    test_long_silence()
    test_presence_hint()
    asyncio.run(test_monitor_gating())
    test_behaviors()
    test_room_silence_boredom()
    test_cpu()

    print("\n[TEST] Percepção sonora validada.")


if __name__ == "__main__":
    main()
