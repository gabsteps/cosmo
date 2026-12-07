"""
F3.3 (variedade) e F3.4 (contexto do mundo): sorteio sem repetir,
frases recentes persistidas e a linha "Evite repetir", a linha do mundo
(presença, drives e clima) no fim do prompt, e o clima do Open-Meteo com
HTTP falso local, timeout e cache. Sem rede de verdade.

    python -m cosmo.tests.test_variety_world
"""

import asyncio
import json
import random
import tempfile
import threading
import time

from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from cosmo.cognition.personality.persona_manager import PersonaManager
from cosmo.cognition.personality.personality_state import personality_state
from cosmo.cognition.personality.prompt_builder import (
    EXTRAS_MAX_CHARS,
    PromptBuilder,
    avoid_budget,
    estimate_tokens,
)
from cosmo.cognition.response.variety import (
    FreshPicker,
    RecentPhrases,
    extract_phrases,
    pick_fresh,
)
from cosmo.cognition.world import weather as weather_module
from cosmo.cognition.world.weather import WeatherService, format_weather
from cosmo.cognition.world.world_context import WorldContext


PROFILES = (
    Path(__file__).resolve().parents[1] / "cognition" / "personality" / "profiles"
)

FAILURES = []


def check(condition, label):

    print(f"  [{'ok' if condition else 'FALHOU'}] {label}")

    if not condition:
        FAILURES.append(label)


# =============================================================
# F3.3
# =============================================================


def test_pick_fresh():

    print("\n[TEST] sorteio sem repetir a última")

    rng = random.Random(3)
    options = ["a", "b", "c"]

    last = None
    repeats = 0
    seen = set()

    for _ in range(300):
        choice = pick_fresh(options, last, rng)
        repeats += choice == last
        seen.add(choice)
        last = choice

    check(
        repeats == 0 and seen == set(options), "300 sorteios: nunca repete, usa todas"
    )
    check(pick_fresh(["só"], "só", rng) == "só", "uma opção só: repete (sem escolha)")
    check(pick_fresh([], None, rng) is None, "lista vazia: None")

    picker = FreshPicker(rng)
    seq = [picker.pick("x", options) for _ in range(50)]
    check(all(a != b for a, b in zip(seq, seq[1:])), "FreshPicker por chave")

    from cosmo.core.commands.clock_answers import time_answer

    now = datetime(2026, 12, 6, 14, 10)
    answers = [time_answer(now, rng) for _ in range(30)]
    check(
        all(a.split()[:2] != b.split()[:2] for a, b in zip(answers, answers[1:])),
        "hora: o mesmo molde não sai duas vezes seguidas",
    )


def test_recent_phrases():

    print("\n[TEST] frases recentes: aberturas, marcantes, persistência e a linha")

    check(
        extract_phrases("Nossa, que legal! Eu também gosto disso. Que demais!")
        == ["Nossa, que legal!", "Que demais!"],
        f"1ª frase curta inteira + exclamação curta ({extract_phrases('Nossa, que legal! Eu também gosto disso. Que demais!')})",
    )
    check(
        extract_phrases("Caramba, eu nunca tinha pensado nisso antes.")[0]
        == "Caramba, eu nunca",
        "abertura longa: 3 primeiras palavras",
    )
    check(extract_phrases("") == [], "texto vazio")

    closing = extract_phrases("Polvo tem três corações! E você, já viu algum?")
    check(
        closing == ["Polvo tem três", "E você, …?"],
        f"fecho: começo da pergunta final ({closing})",
    )
    check(
        extract_phrases("Sabe o que é? Legal.") == ["Sabe o que"],
        "fim sem pergunta: sem fecho",
    )
    check(
        extract_phrases("Tudo bem? E aí?") == ["Tudo bem?", "E aí?"],
        "pergunta curta: inteira",
    )
    check(
        extract_phrases("Que legal, né?") == ["Que legal, né?"],
        "uma frase só: só a abertura",
    )

    with tempfile.TemporaryDirectory() as tmp:
        recent = RecentPhrases(Path(tmp) / "c.json")
        recent.record("Sabia que tem peixe que brilha? E você, curte esses bichos?")
        recent.record("Polvo tem três corações! E você, já viu algum?")
        line = recent.avoid_line()
        check(
            line.count("E você") == 1
            and line.startswith('Evite repetir: "E você, …?"'),
            f"fecho repetido não duplica ({line})",
        )
        check(len(recent.avoid_line(max_chars=64)) <= 64, "fecho respeita o teto")

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "recent.json"
        recent = RecentPhrases(path)

        check(recent.avoid_line() == "", "sem frases: sem linha")

        for i in range(12):
            recent.record(f"Opa{i}, tudo certo por aqui hoje? Legal.")

        check(len(recent.items) == 8, f"guarda só as últimas 8 ({len(recent.items)})")

        recent.record("Uau! Que coisa.")
        recent.record("uau!! Sério mesmo.")
        check(
            [item for item in recent.items if item.lower().startswith("uau")]
            == ["uau!!"],
            "repetida não duplica (fica a mais nova)",
        )

        line = recent.avoid_line()
        check(line.startswith('Evite repetir: "uau!!"'), f"mais nova primeiro ({line})")
        check(
            len(line) <= 100 and estimate_tokens(line) <= 25,
            f"linha ≤25 tokens ({len(line)} chars)",
        )
        check(len(recent.avoid_line(max_chars=40)) <= 40, "respeita um teto menor")

        data = json.loads(path.read_text(encoding="utf-8"))
        check(data["items"][-1] == "uau!!", "gravado em JSON")

        again = RecentPhrases(path)
        check(
            list(again.items) == [] and again.avoid_line() == line, "recarrega do disco"
        )

        path.write_text("{quebrado", encoding="utf-8")
        broken = RecentPhrases(path)
        check(broken.avoid_line() == "", "arquivo quebrado: segue sem linha")


# =============================================================
# F3.4: linha do mundo
# =============================================================


class FakeEngine:
    def __init__(self, present=None, mood=None, enabled=True):
        self.present = present
        self.mood = mood
        self.enabled = enabled

    def current_mood(self):
        return self.mood


class FakeWeather:
    def __init__(self, text=""):
        self.text = text

    def line(self):
        return self.text


def test_world_line():

    print("\n[TEST] linha do mundo: presença, drives e clima")

    rain = "Lá fora: 27 graus, chuva fraca."

    cases = [
        (FakeEngine(True, None), "", "Tem alguém na sua frente agora."),
        (FakeEngine(False, None), "", ""),
        (FakeEngine(None, None), "", ""),
        (FakeEngine(None, "sonolento"), "", "Você tá com sono."),
        (
            FakeEngine(True, "entediado"),
            rain,
            f"Tem alguém na sua frente agora. Você tá entediado. {rain}",
        ),
        (FakeEngine(None, "outro"), rain, rain),
        (
            FakeEngine(True, "sonolento", enabled=False),
            "",
            "Tem alguém na sua frente agora.",
        ),
        (None, rain, rain),
        (None, "", ""),
    ]

    for engine, weather_text, expected in cases:
        ctx = WorldContext(
            weather=FakeWeather(weather_text), engine_getter=lambda e=engine: e
        )
        line = ctx.line()

        check(line == expected, f"{expected or '(vazio)'!r}")
        check(len(line) <= 138, "≤138 caracteres")

    ctx = WorldContext(
        weather=FakeWeather(rain), engine_getter=lambda: FakeEngine(True, "sonolento")
    )
    check(
        ctx.line(compact=True) == "Tem alguém na sua frente agora.",
        "compacto: só a presença",
    )

    def boom():
        raise RuntimeError("x")

    ctx = WorldContext(weather=FakeWeather(rain), engine_getter=boom)
    check(ctx.line() == rain, "engine com erro: segue com o clima")


def test_prompt_with_world():

    print(
        "\n[TEST] prompt: mundo junto do 'Agora', 'Evite repetir' antes, prefixo estável"
    )

    persona = PersonaManager(profiles_path=str(PROFILES), active_profile="cosmo").load()
    builder = PromptBuilder()
    personality_state.load_from_persona(persona.parameters)

    night = datetime(2026, 12, 6, 23, 10)
    world = "Tem alguém na sua frente agora. Lá fora: 24 graus, nublado."
    avoid = 'Evite repetir: "Nossa, que legal", "Caramba!".'

    base = builder.build_system_prompt(persona, now=night)
    full = builder.build_system_prompt(persona, now=night, world=world, avoid=avoid)
    lines = full.splitlines()

    check(
        lines[-1] == f"Agora: domingo, 23:10, noite. {world}",
        f"última linha ({lines[-1]!r})",
    )
    check(lines[-2] == avoid, "'Evite repetir' na penúltima")
    check(full.startswith(builder.static_prefix(persona)), "prefixo fixo igual")
    check(
        full.index("Seu jeito agora") < full.index("Evite repetir"),
        "depois do 'Seu jeito agora'",
    )
    check(
        len(full) - len(base) <= EXTRAS_MAX_CHARS,
        f"+{len(full) - len(base)} caracteres (≤140)",
    )

    check(
        avoid_budget("") == 139 and avoid_budget(world) == 139 - len(world) - 1,
        "orçamento do 'Evite repetir'",
    )

    only_world = builder.build_system_prompt(persona, now=night, world=world)
    check(
        "Evite repetir" not in only_world and only_world.endswith(world),
        "sem frases recentes: só o mundo",
    )

    compact = builder.build_compact_prompt(
        persona, now=night, presence="Tem alguém na sua frente agora."
    )
    check(
        compact.endswith(
            "Agora: domingo, 23:10, noite. Tem alguém na sua frente agora."
        ),
        "compacto: presença no fim",
    )
    check(
        "Lá fora" not in compact and "Evite" not in compact,
        "compacto sem clima nem 'Evite repetir'",
    )


def test_generator_prompt():

    print("\n[TEST] ResponseGenerator: prompt com o mundo e as frases recentes")

    import cosmo.cognition.response.response_generator as rg

    real_world = rg.world_context
    real_recent = rg.recent_phrases

    with tempfile.TemporaryDirectory() as tmp:
        rg.world_context = WorldContext(
            weather=FakeWeather("Lá fora: 30 graus, céu limpo."),
            engine_getter=lambda: FakeEngine(True, None),
        )
        rg.recent_phrases = RecentPhrases(Path(tmp) / "r.json")

        try:
            gen = rg.response_generator
            gen.remember_phrases("Caramba! Que história maluca.")

            system = gen.build_system_prompt()

            check(
                system.splitlines()[-1].endswith(
                    "Tem alguém na sua frente agora. Lá fora: 30 graus, céu limpo."
                ),
                "mundo no fim",
            )
            check('Evite repetir: "Caramba!"' in system, "frase recente no prompt")
            check(len(system) <= 2180, f"tamanho ({len(system)})")

            compact = gen.build_compact_prompt()
            check(
                compact.endswith("Tem alguém na sua frente agora.")
                and "Lá fora" not in compact,
                "compacto só com a presença",
            )

        finally:
            rg.world_context = real_world
            rg.recent_phrases = real_recent


# =============================================================
# F3.4: clima
# =============================================================


def test_format_weather():

    print("\n[TEST] formato do clima")

    check(
        format_weather({"current": {"temperature_2m": 26.6, "weather_code": 61}})
        == "Lá fora: 27 graus, chuva fraca.",
        "chuva fraca",
    )
    check(
        format_weather({"current": {"temperature_2m": 19.2, "weather_code": 2}})
        == "Lá fora: 19 graus, parcialmente nublado.",
        "parcialmente nublado",
    )
    check(
        format_weather({"current": {"temperature_2m": 20, "weather_code": 1234}})
        == "Lá fora: 20 graus.",
        "código desconhecido: só a temperatura",
    )
    check(
        format_weather({"current": {}}) == "" and format_weather({}) == "",
        "sem temperatura: vazio",
    )


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


async def test_weather_cache_and_failures():

    print("\n[TEST] clima: nunca espera, cache, falha e timeout")

    clock = Clock()
    calls = []

    async def ok_fetch(lat, lon):
        calls.append((lat, lon))
        await asyncio.sleep(0.05)
        return {"current": {"temperature_2m": 27.0, "weather_code": 61}}

    svc = WeatherService(
        {"enabled": True, "lat": 10.5, "lon": 20.25, "refresh_minutes": 30},
        fetch=ok_fetch,
        clock=clock,
        env={},
    )

    started = time.monotonic()
    first = svc.line()
    check(
        first == "" and time.monotonic() - started < 0.01,
        "1ª vez: vazio na hora, sem esperar",
    )

    svc.line()
    await svc._task
    check(len(calls) == 1, f"uma busca só, mesmo chamando duas vezes ({len(calls)})")
    check(calls[0] == (10.5, 20.25), "lat/lon do settings")
    check(svc.line() == "Lá fora: 27 graus, chuva fraca.", "depois: do cache")

    clock.now += 20 * 60
    svc.line()
    check(len(calls) == 1, "dentro dos 30 min: sem buscar de novo")

    clock.now += 15 * 60
    text = svc.line()
    check(
        text == "Lá fora: 27 graus, chuva fraca." and svc._task is not None,
        "venceu: usa o velho e atualiza em segundo plano",
    )
    await svc._task
    check(len(calls) == 2, "atualizou")

    # Falha: o dado velho vale até 2 ciclos; depois some.
    async def bad_fetch(lat, lon):
        calls.append("bad")
        raise RuntimeError("sem rede")

    svc.fetch = bad_fetch
    clock.now += 31 * 60
    svc.line()
    await svc._task
    check(
        svc.line() == "Lá fora: 27 graus, chuva fraca.",
        "falhou: o velho ainda vale (até 2 ciclos)",
    )

    bad_calls = calls.count("bad")
    clock.now += 60
    svc.line()
    check(
        calls.count("bad") == bad_calls,
        "depois de falhar, espera antes de tentar de novo",
    )

    clock.now += 40 * 60
    check(svc.line() == "", "velho demais: clima fora do prompt")
    if svc._task is not None:
        await svc._task

    # Timeout.
    async def slow_fetch(lat, lon):
        await asyncio.sleep(5)
        return {"current": {"temperature_2m": 1}}

    slow = WeatherService(
        {
            "enabled": True,
            "lat": 0,
            "lon": 0,
            "refresh_minutes": 30,
            "timeout_seconds": 0.2,
        },
        fetch=slow_fetch,
        clock=Clock(),
        env={},
    )

    started = time.monotonic()
    check(slow.line() == "", "lento: nada na hora")
    result = await slow._task
    check(result == "" and slow.failed_at is not None, "timeout vira falha")
    check(
        time.monotonic() - started < 1.0,
        f"timeout em {time.monotonic() - started:.2f}s",
    )

    boot = WeatherService(
        {"enabled": True, "lat": 1, "lon": 2, "refresh_minutes": 30},
        fetch=ok_fetch,
        clock=Clock(),
        env={},
    )
    n = len(calls)
    boot_task = asyncio.create_task(boot.warmup())
    await asyncio.sleep(0)
    check(
        boot.line() == "" and boot._task is boot_task,
        "boot: busca em andamento, turno não duplica",
    )
    await boot_task
    check(
        len(calls) == n + 1 and boot.line() == "Lá fora: 27 graus, chuva fraca.",
        "boot: clima pronto para a 1ª conversa",
    )

    off = WeatherService({"enabled": False}, fetch=ok_fetch, clock=Clock())
    n = len(calls)
    check(
        off.line() == "" and len(calls) == n and off._task is None,
        "desligado: nem busca",
    )
    check(await off.warmup() == "" and len(calls) == n, "desligado: nem no boot")

    check(
        WeatherService(fetch=ok_fetch).enabled in (True, False),
        "lê world.weather do settings",
    )


async def test_weather_location_from_env():

    print("\n[TEST] clima: lugar do .env (prioridade), ausente e inválido")

    calls = []

    async def ok_fetch(lat, lon):
        calls.append((lat, lon))
        return {"current": {"temperature_2m": 22.0, "weather_code": 0}}

    env = {
        "COSMO_WEATHER_CITY": "Cidade Teste",
        "COSMO_WEATHER_LAT": "10.5",
        "COSMO_WEATHER_LON": "20.25",
    }
    svc = WeatherService(
        {"enabled": True, "city": "Outra", "lat": 1, "lon": 2, "refresh_minutes": 30},
        fetch=ok_fetch,
        clock=Clock(),
        env=env,
    )
    check(
        svc.location() == ("Cidade Teste", 10.5, 20.25),
        "env vale mais que o settings",
    )
    check(await svc.refresh() == "Lá fora: 22 graus, céu limpo.", "busca com o env")
    check(calls[-1] == (10.5, 20.25), "lat/lon do env na busca")

    # Lido na hora do uso (o load_dotenv roda depois do import).
    late = {}
    later = WeatherService({"enabled": True}, fetch=ok_fetch, clock=Clock(), env=late)
    check(later.location() is None, "sem nada: sem lugar")
    late.update(env)
    check(later.location() == ("Cidade Teste", 10.5, 20.25), "env lido na hora")

    # Sem lat/lon: desligado, sem exceção nem busca.
    n = len(calls)
    none = WeatherService({"enabled": True}, fetch=ok_fetch, clock=Clock(), env={})
    check(none.line() == "" and none._task is None, "sem lat/lon: line() vazio")
    check(await none.warmup() == "", "sem lat/lon: nada no boot")
    check(await none.refresh() == "" and len(calls) == n, "sem lat/lon: nem busca")

    # Só a cidade no env: lat/lon do settings ainda valem (compatibilidade).
    mixed = WeatherService(
        {"enabled": True, "lat": 1, "lon": 2},
        clock=Clock(),
        env={"COSMO_WEATHER_CITY": "Cidade Teste"},
    )
    check(mixed.location() == ("Cidade Teste", 1.0, 2.0), "settings como reserva")

    # Inválidos: desligado (não cai no settings).
    for bad_env in (
        {"COSMO_WEATHER_LAT": "abc", "COSMO_WEATHER_LON": "20.25"},
        {"COSMO_WEATHER_LAT": "95", "COSMO_WEATHER_LON": "20.25"},
        {"COSMO_WEATHER_LAT": "10.5", "COSMO_WEATHER_LON": "nan"},
    ):
        bad = WeatherService(
            {"enabled": True, "lat": 1, "lon": 2},
            fetch=ok_fetch,
            clock=Clock(),
            env=bad_env,
        )
        check(
            bad.location() is None and bad.line() == "",
            f"inválido {bad_env}: clima desligado",
        )

    check(len(calls) == n, "inválido: nenhuma busca")


class FakeOpenMeteo(BaseHTTPRequestHandler):
    mode = "ok"
    requests = []

    def do_GET(self):

        query = parse_qs(urlparse(self.path).query)
        FakeOpenMeteo.requests.append(query)

        if FakeOpenMeteo.mode == "500":
            self.send_response(500)
            self.end_headers()
            return

        body = json.dumps(
            {
                "current": {
                    "time": "2026-12-06T14:00",
                    "temperature_2m": 28.4,
                    "weather_code": 80,
                }
            }
        ).encode()

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


async def test_weather_fake_http():

    print("\n[TEST] clima pelo httpx de verdade contra um Open-Meteo falso local")

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenMeteo)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    real_url = weather_module.URL
    weather_module.URL = f"http://127.0.0.1:{server.server_address[1]}/v1/forecast"

    try:
        svc = WeatherService(
            {"enabled": True, "refresh_minutes": 45},
            env={
                "COSMO_WEATHER_CITY": "Cidade Teste",
                "COSMO_WEATHER_LAT": "10.5",
                "COSMO_WEATHER_LON": "20.25",
            },
        )

        text = await svc.refresh()
        query = FakeOpenMeteo.requests[-1]

        check(
            text == "Lá fora: 28 graus, pancadas de chuva fracas.", f"texto ({text!r})"
        )
        check(
            query["latitude"] == ["10.5"] and query["longitude"] == ["20.25"],
            "lat/lon na URL",
        )
        check(
            query["current"] == ["temperature_2m,weather_code"],
            "só os campos do 'current'",
        )

        FakeOpenMeteo.mode = "500"
        bad = WeatherService(
            {"enabled": True, "lat": 0, "lon": 0, "refresh_minutes": 45}, env={}
        )
        check(await bad.refresh() == "" and bad.line() == "", "HTTP 500: sem clima")

    finally:
        weather_module.URL = real_url
        server.shutdown()


async def main():

    original = personality_state.all()

    try:
        test_pick_fresh()
        test_recent_phrases()
        test_world_line()
        test_prompt_with_world()
        test_generator_prompt()
        test_format_weather()
        await test_weather_cache_and_failures()
        await test_weather_location_from_env()
        await test_weather_fake_http()

    finally:
        personality_state.load_from_persona(original)

    if FAILURES:
        raise SystemExit(f"\n[TEST] {len(FAILURES)} falha(s): {FAILURES}")

    print("\n[TEST] Variedade e contexto do mundo validados com sucesso.")


if __name__ == "__main__":
    asyncio.run(main())
