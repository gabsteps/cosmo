"""
F1.5 / F1.6: tag de emoção, divisão em frases, streaming no roteador
(fallback antes da 1ª frase, falha depois dela) e a fala em partes até
a janela de continuação. Servidor HTTP falso local; nada toca som (o
TTS é trocado por um falso).

    python -m cosmo.tests.test_speech_stream

Modelos do servidor falso (SSE em /<provider>/v1/chat/completions):
  sse-ok         tag + 3 frases, pausa no meio, raciocínio e usage
  sse-dieearly   "[feliz] Oi, tu" e erro no stream (antes da 1ª frase)
  sse-rate       429
  sse-slow       demora 2 s para começar (timeout)
  sse-dieafter   1ª frase completa e erro no meio da 2ª
  sse-stall      1ª frase completa e para de mandar (timeout de leitura)
  sse-think      <think>...</think> antes da tag
  sse-json       ignora stream: true (JSON inteiro)
  sse-newlines   "[triste]\\n\\nOpa.\\n\\nTô aqui. 😂"
POST /ollama/api/chat: NDJSON do Ollama.
"""

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

_REAL_DB = Path(__file__).resolve().parents[1] / "data/database/cosmo.db"
_TMP_DIR = tempfile.mkdtemp(prefix="cosmo-speech-test-")
_TMP_DB = Path(_TMP_DIR) / "cosmo.db"

if "COSMO_DB_PATH" not in os.environ:
    _dst = sqlite3.connect(_TMP_DB)

    if _REAL_DB.exists():
        _src = sqlite3.connect(f"file:{_REAL_DB}?mode=ro", uri=True)
        _src.backup(_dst)
        _src.close()

    _dst.close()

    os.environ["COSMO_DB_PATH"] = str(_TMP_DB)

import asyncio
import json
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cosmo.ai.llm.budget import LLMBudget
from cosmo.ai.llm.circuit_breaker import CircuitBreakerRegistry
from cosmo.ai.llm.providers.base import ThinkFilter
from cosmo.ai.llm.router import LLMRouter

from cosmo.cognition.response.speech_stream import (
    SentenceSplitter,
    SpeechStream,
    TagReader,
    parse_emotion,
    split_sentences,
)

from cosmo.cognition.response.response_generator import (
    response_generator,
    speech_filter,
)


REQUESTS = Counter()

MESSAGES = [
    {"role": "system", "content": "Você é o Cosmo."},
    {"role": "user", "content": "por que a lua muda?"},
]


def check(condition, message):

    if not condition:
        raise AssertionError(message)

    print(f"  ok: {message}")


# =============================================================
# Servidor falso
# =============================================================


def _sse(content=None, reasoning=None, model="fake", usage=None, finish=None):

    delta = {}

    if content is not None:
        delta["content"] = content

    if reasoning is not None:
        delta["reasoning"] = reasoning

    chunk = {
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }

    if usage:
        chunk["x_groq"] = {"usage": usage}

    return f"data: {json.dumps(chunk)}\n\n".encode()


SCRIPTS = {
    "sse-ok": [
        _sse(reasoning="pensando na lua"),
        _sse("[curi"),
        _sse("oso] Sério? "),
        _sse("Como assim? Eu"),
        _sse(" nunca vi isso. "),
        0.6,
        _sse("Me conta tudo!"),
        _sse(
            finish="stop",
            usage={"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62},
        ),
        b"data: [DONE]\n\n",
    ],
    "sse-dieearly": [
        _sse("[feliz] Oi, tu"),
        b'data: {"error": {"message": "upstream caiu"}}\n\n',
    ],
    "sse-dieafter": [
        _sse("[feliz] Primeira frase completa aqui. "),
        _sse("Segunda pela"),
        0.2,
        b'data: {"error": {"message": "upstream caiu"}}\n\n',
    ],
    "sse-stall": [
        _sse("[bravo] Primeira frase completa aqui. "),
        _sse("e depois"),
        2.5,
        _sse(" nunca chega."),
        b"data: [DONE]\n\n",
    ],
    "sse-think": [
        _sse("<think>vou pensar"),
        _sse(" bem</th"),
        _sse("ink>[feliz] Pensei bem nisso agora. "),
        _sse("Tchau!"),
        b"data: [DONE]\n\n",
    ],
    "sse-newlines": [
        _sse("[triste]\n\n"),
        _sse("Opa.\n\nTô aqui com você, viu? 😂"),
        b"data: [DONE]\n\n",
    ],
}


class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, status, body):

        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):

        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        model = payload.get("model", "")

        REQUESTS[model] += 1

        try:
            if self.path.endswith("/api/chat"):
                self._ollama(model, payload)
                return

            if model == "sse-rate":
                self._json(429, {"error": {"message": "rate"}})
                return

            if model == "sse-json":
                self._json(
                    200,
                    {
                        "model": model,
                        "choices": [
                            {
                                "message": {
                                    "content": "[surpreso] Nossa! Resposta inteira de uma vez."
                                }
                            }
                        ],
                    },
                )
                return

            if model == "sse-slow":
                time.sleep(2.0)

            script = SCRIPTS.get(model, SCRIPTS["sse-ok"])

            assert payload.get("stream") is True

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            for item in script:
                if isinstance(item, float):
                    time.sleep(item)
                    continue

                self.wfile.write(item)
                self.wfile.flush()

        except BrokenPipeError, ConnectionResetError:
            pass

    def _ollama(self, model, payload):

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()

        for piece in ("Oi! Eu sou ", "o Cosmo, tudo bem? ", "Que legal."):
            self.wfile.write(
                (
                    json.dumps(
                        {"model": model, "message": {"content": piece}, "done": False}
                    )
                    + "\n"
                ).encode()
            )
            self.wfile.flush()

        self.wfile.write(
            (
                json.dumps(
                    {
                        "model": model,
                        "done": True,
                        "prompt_eval_count": 30,
                        "eval_count": 9,
                    }
                )
                + "\n"
            ).encode()
        )


def start_server():

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler)
    server.daemon_threads = True

    threading.Thread(target=server.serve_forever, daemon=True).start()

    return server, f"http://127.0.0.1:{server.server_address[1]}"


def remote(name, base, models, timeout=1.0):

    os.environ[f"FAKE_KEY_{name.upper()}"] = f"chave-{name}"

    return {
        "name": name,
        "type": "openai_compatible",
        "base_url": f"{base}/{name}/v1",
        "api_key_env": f"FAKE_KEY_{name.upper()}",
        "models": models,
        "timeout": timeout,
        "max_models_per_request": 3,
    }


def make_router(providers, **cfg):

    return LLMRouter(
        cfg={
            "temperature": 0.4,
            "max_tokens": 100,
            "total_timeout_seconds": cfg.pop("total_timeout_seconds", 10),
            "local_reserve_seconds": 0,
            "min_attempt_seconds": 0.3,
            "max_attempts_per_request": 6,
            "providers": providers,
            **cfg,
        },
        budget=LLMBudget({"persist": False}),
        breakers=CircuitBreakerRegistry({}),
    )


def new_stream(log=None):

    log = log if log is not None else []

    async def on_start(stream):
        log.append(("start", time.monotonic(), stream.emotion))

    return SpeechStream(on_start=on_start, text_filter=speech_filter), log


# =============================================================
# Partes puras
# =============================================================


def test_tag_parser():

    print("\n[TEST] tag de emoção (variações e ausência)")

    cases = {
        "[curioso] Sério? Como assim?": ("curioso", "Sério? Como assim?"),
        "(feliz) Oi!": ("feliz", "Oi!"),
        "[Feliz] Oi!": ("feliz", "Oi!"),
        "[sem graça] Ih...": ("sem_graca", "Ih..."),
        "**[feliz]** Oba!": ("feliz", "Oba!"),
        "[feliz]: Oba!": ("feliz", "Oba!"),
        "[SURPRESO]\n\nNossa!": ("surpreso", "Nossa!"),
        "[confuso] Hã?": ("curioso", "Hã?"),
        "[preocupado] Tá tudo bem?": ("triste", "Tá tudo bem?"),
        "[xpto] Oi": ("neutro", "Oi"),
        "Oi, tudo bem?": ("neutro", "Oi, tudo bem?"),
        "[feliz Oi tudo bem": ("feliz", "Oi tudo bem"),
        "Feliz aniversário!": ("neutro", "Feliz aniversário!"),
        "Oi [feliz] tudo.": ("neutro", "Oi tudo."),
        "": ("neutro", ""),
    }

    for text, expected in cases.items():
        check(parse_emotion(text) == expected, f"{text!r} -> {expected}")

    # Pedaço a pedaço (streaming), até caractere por caractere.
    for text in ("[curioso] Sério?", "**[sem graça]**: Ih", "Oi, sem tag"):
        reader = TagReader()
        out = "".join(reader.feed(char) for char in text) + reader.flush()

        check(
            (reader.emotion, out.strip()) == parse_emotion(text),
            f"streaming caractere a caractere: {text!r}",
        )


def test_sentences():

    print("\n[TEST] divisão em frases")

    check(
        split_sentences(
            "Sério? Como assim? Eu nunca vi isso. Me conta tudo... Agora! Tá bom?"
        )
        == [
            "Sério? Como assim?",
            "Eu nunca vi isso.",
            "Me conta tudo...",
            "Agora! Tá bom?",
        ],
        "frases curtas (< 12) juntam com a seguinte",
    )
    check(
        split_sentences("A lua tem 4.5 bilhões de anos. Legal, né")
        == ["A lua tem 4.5 bilhões de anos.", "Legal, né"],
        "ponto sem espaço (número) não corta; o fim do stream fecha a última",
    )
    check(
        split_sentences("Nossa… que coisa estranha! Mesmo.")
        == ["Nossa… que coisa estranha!", "Mesmo."],
        "reticências (…) e a sobra curta no fim",
    )

    splitter = SentenceSplitter()
    got = []

    for piece in ("Eu acho que", " sim. Mas", " talvez não! Ok"):
        got += splitter.feed(piece)

    check(got == ["Eu acho que sim.", "Mas talvez não!"], f"incremental: {got}")
    check(splitter.flush() == "Ok", "resto no fim")

    flt = ThinkFilter()
    out = (
        "".join(flt.feed(c) for c in ("Oi <thi", "nk>segredo</th", "ink> tudo bem?"))
        + flt.flush()
    )
    check(
        out == "Oi  tudo bem?" and "segredo" not in out,
        "<think> partido entre pedaços some",
    )


async def test_speech_stream_unit():

    print("\n[TEST] SpeechStream: tag fora da fala, filtros, reset e queda")

    stream, log = new_stream()

    for piece in (
        "[tri",
        "ste]\n\n",
        "Opa.\n\nTô aqui 😂 com você. ",
        "[triste] E",
        " mais isso!",
    ):
        await stream.feed(piece)

    await stream.finish()
    stream.close()

    spoken = [s async for s in stream.sentences()]

    check(stream.emotion == "triste", "emoção lida da tag")
    check(
        spoken == ["Opa. Tô aqui com você.", "E mais isso!"],
        f"frases filtradas: {spoken}",
    )
    check(
        not any("[" in s or "😂" in s or "\n" in s for s in spoken),
        "sem tag, emoji ou quebra de linha",
    )
    check(len(log) == 1 and log[0][2] == "triste", "on_start uma vez, com a emoção")

    stream, log = new_stream()
    await stream.feed("[feliz] Oi, tu")
    check(not stream.committed, "nada falado antes de uma frase completa")
    stream.reset()
    await stream.feed("[bravo] Outra resposta inteira.")
    await stream.finish()
    check(
        stream.emotion == "bravo" and stream.text == "Outra resposta inteira.",
        "reset recomeça do zero",
    )

    stream, log = new_stream()
    await stream.feed("[feliz] Primeira frase completa. Segunda pela")
    await stream.finish(drop_partial=True)
    check(
        stream.text == "Primeira frase completa.",
        "queda: o pedaço sem fim de frase não é falado",
    )


# =============================================================
# Roteador com streaming
# =============================================================


async def test_router_stream_ok(base):

    print("\n[TEST] stream: 1ª frase cedo, raciocínio fora, usage")

    router = make_router([remote("s_ok", base, ["sse-ok"])])
    stream, log = new_stream()

    started = time.monotonic()
    result = await router.generate(MESSAGES, sink=stream)
    ended = time.monotonic()

    await stream.finish()

    check(result.provider == "s_ok" and not result.truncated, "respondeu pelo stream")
    check(stream.emotion == "curioso", "tag [curioso] separada")
    check(
        stream.parts == ["Sério? Como assim?", "Eu nunca vi isso.", "Me conta tudo!"],
        f"frases: {stream.parts}",
    )
    check(
        log[0][1] - started < 0.5 and ended - log[0][1] > 0.4,
        "1ª frase saiu antes do fim do stream",
    )
    check(
        "pensando" not in result.text and "[curioso]" in result.text,
        "raciocínio descartado; tag no texto bruto",
    )
    check(
        result.prompt_tokens == 50 and result.total_tokens == 62, "usage do x_groq lido"
    )

    await router.aclose()


async def test_router_fallback_before_first_sentence(base):

    print("\n[TEST] stream: falha ANTES da 1ª frase segue para o próximo provider")

    for model in ("sse-dieearly", "sse-rate", "sse-slow"):
        REQUESTS.clear()

        router = make_router(
            [remote("s_bad", base, [model]), remote("s_good", base, ["sse-json"])]
        )
        stream, log = new_stream()

        result = await router.generate(MESSAGES, sink=stream)
        await stream.finish()

        check(
            result.provider == "s_good"
            and stream.text == "Nossa! Resposta inteira de uma vez."
            and stream.emotion == "surpreso",
            f"{model}: respondeu o próximo, do zero ({stream.text!r})",
        )
        check(
            "Oi" not in stream.text, f"{model}: nada do provider que falhou foi falado"
        )
        check(
            router.breakers.check("s_bad", model) is not None,
            f"{model}: breaker do que falhou registrou",
        )

        await router.aclose()


async def test_router_failure_after_first_sentence(base):

    print("\n[TEST] stream: falha DEPOIS da 1ª frase termina com o que foi falado")

    for model in ("sse-dieafter", "sse-stall"):
        REQUESTS.clear()

        router = make_router(
            [remote("s_mid", base, [model]), remote("s_next", base, ["sse-json"])]
        )
        stream, log = new_stream()

        result = await router.generate(MESSAGES, sink=stream)
        await stream.finish(drop_partial=result.truncated)

        check(
            result.truncated and result.provider == "s_mid",
            f"{model}: resultado parcial",
        )
        check(
            stream.text == "Primeira frase completa aqui.",
            f"{model}: só a frase completa ({stream.text!r})",
        )
        check(
            REQUESTS["sse-json"] == 0,
            f"{model}: não repetiu a resposta por outro provider",
        )
        check(
            router.breakers.check("s_mid", model) is not None,
            f"{model}: falha conta no breaker",
        )
        check(
            router.layer_counts["remote"] == 1, f"{model}: conta como resposta remota"
        )

        await router.aclose()


async def test_router_misc(base):

    print(
        "\n[TEST] stream: <think>, JSON sem stream, quebras de linha, Ollama, template"
    )

    router = make_router([remote("s_think", base, ["sse-think"])])
    stream, _ = new_stream()
    await router.generate(MESSAGES, sink=stream)
    await stream.finish()
    check(
        stream.emotion == "feliz" and "pensar" not in stream.text,
        f"<think> nunca chega à fala ({stream.text!r})",
    )
    await router.aclose()

    router = make_router([remote("s_nl", base, ["sse-newlines"])])
    stream, _ = new_stream()
    await router.generate(MESSAGES, sink=stream)
    await stream.finish()
    check(
        stream.emotion == "triste" and stream.text == "Opa. Tô aqui com você, viu?",
        f"quebras de linha viram espaço e o emoji sai ({stream.text!r})",
    )
    await router.aclose()

    router = make_router(
        [
            {
                "name": "ollama-fake",
                "type": "ollama",
                "base_url": f"{base}/ollama",
                "models": ["nd-ok"],
                "timeout": 2,
            }
        ]
    )
    stream, _ = new_stream()
    result = await router.generate(MESSAGES, sink=stream)
    await stream.finish()
    check(
        result.layer == "local"
        and stream.emotion == "neutro"
        and stream.parts == ["Oi! Eu sou o Cosmo, tudo bem?", "Que legal."]
        and result.completion_tokens == 9,
        f"Ollama NDJSON sem tag = neutro ({stream.parts})",
    )
    await router.aclose()

    router = make_router([])
    stream, _ = new_stream()
    result = await router.generate(MESSAGES, sink=stream)
    await stream.finish()
    check(
        result.layer == "template" and stream.text,
        "template também vai para a fala em partes",
    )


# =============================================================
# Gerador, TTS em partes e pipeline
# =============================================================


async def test_generator_history(base):

    print("\n[TEST] ResponseGenerator: histórico sem a tag; streaming e sem streaming")

    from cosmo.cognition.conversation.conversation_manager import conversation_manager

    conversation_manager.clear()

    router = make_router([remote("g_ok", base, ["sse-ok"])])
    stream, _ = new_stream()

    reply = await response_generator.generate(
        "por que a lua muda?", llm_provider=router, speech=stream
    )

    history = conversation_manager.get_history()

    check(
        reply == "Sério? Como assim? Eu nunca vi isso. Me conta tudo!",
        f"resposta inteira ({reply!r})",
    )
    check(reply.emotion == "curioso", "emoção no Reply")
    check(
        history[-1]["content"] == str(reply) and "[" not in history[-1]["content"],
        "histórico sem a tag",
    )

    class Plain:
        async def generate(self, messages):
            return "**[Feliz]** Oba, que legal! 😄"

    reply = await response_generator.generate(
        "ganhei um cachorro", llm_provider=Plain()
    )

    check(
        reply == "Oba, que legal!" and reply.emotion == "feliz",
        f"sem streaming: tag fora ({reply!r})",
    )
    check(
        conversation_manager.get_history()[-1]["content"] == "Oba, que legal!",
        "histórico sem tag (sem streaming)",
    )

    conversation_manager.clear()
    await router.aclose()


async def test_tts_stream_window():

    print(
        "\n[TEST] TTS em partes: janela só depois da ÚLTIMA frase; rosto com a emoção"
    )

    from cosmo.audio.tts.tts_manager import tts_manager
    from cosmo.audio.tts.tts_pipeline import tts_pipeline
    from cosmo.core.runtime.runtime_state import runtime_state
    from cosmo.interfaces.face.face_controller import face_controller

    events = []
    emotions = []

    async def fake_parts(parts):
        async for sentence in parts:
            events.append(("speak", sentence, runtime_state.mode))
            await asyncio.sleep(0.05)

    real_parts = tts_manager.speak_parts
    real_emotion = face_controller.set_emotion
    tts_manager.speak_parts = fake_parts
    face_controller.set_emotion = emotions.append

    class Sessions:
        follow_up_seconds = 6

    class FakeFollowUp:
        sessions = Sessions()

        def should_open_window(self):
            events.append(("decide", None, runtime_state.mode))
            return True

        def note_speech_failed(self):
            events.append(("failed", None, None))

        async def run_window(self):
            events.append(("window", None, runtime_state.mode))
            runtime_state.set_idle()

    try:
        stream, _ = new_stream()
        await stream.feed("[surpreso] Uau, que coisa incrível! ")

        task = asyncio.create_task(
            tts_pipeline.speak_stream(stream, follow_up=FakeFollowUp())
        )

        await asyncio.sleep(0.2)
        check(
            runtime_state.mode == "speaking", "fala começou com o LLM ainda escrevendo"
        )
        check(
            not any(kind == "decide" for kind, _, _ in events),
            "nada de janela entre frases",
        )

        await stream.feed("E tem mais uma coisa aqui. ")
        await asyncio.sleep(0.2)
        await stream.feed("Fim da história.")
        await stream.finish()
        stream.close()

        await asyncio.wait_for(task, 5)

        kinds = [kind for kind, _, _ in events]

        check(
            kinds == ["speak", "speak", "speak", "decide", "window"],
            f"3 frases, depois a decisão e a janela ({kinds})",
        )
        check(
            all(mode == "speaking" for kind, _, mode in events if kind == "speak"),
            "modo speaking em todas as frases",
        )
        check(emotions == ["surpreso"], f"rosto recebeu a emoção ({emotions})")

    finally:
        tts_manager.speak_parts = real_parts
        face_controller.set_emotion = real_emotion
        runtime_state.set_idle()


async def test_pipeline_streaming(base):

    print(
        "\n[TEST] pipeline com streaming: fala antes do fim do LLM, cooldown só no fim"
    )

    from cosmo.audio.tts.tts_manager import tts_manager
    from cosmo.cognition.conversation.conversation_pipeline import ConversationPipeline
    from cosmo.cognition.conversation.conversation_manager import conversation_manager
    from cosmo.core.config.settings_manager import config
    from cosmo.core.events.async_event_bus import async_event_bus
    from cosmo.core.events.event_types import RESPONSE_GENERATED, TTS_FINISHED
    from cosmo.core.events.listeners import tts_listener

    tts_listener.register(async_event_bus)
    from cosmo.core.runtime.runtime_state import runtime_state

    check(config.get("llm", "streaming") is True, "llm.streaming: true no settings")

    conversation_manager.clear()

    spoken = []
    modes = []
    payloads = []
    finished = []

    async def fake_parts(parts):
        async for sentence in parts:
            spoken.append((time.monotonic(), sentence))
            await asyncio.sleep(0.1)

    async def on_response(payload):
        payloads.append(payload)

    async def on_finished(payload):
        finished.append((time.monotonic(), payload.get("text")))

    real_parts = tts_manager.speak_parts
    tts_manager.speak_parts = fake_parts
    real_cooldown = None

    from cosmo.audio.tts.tts_pipeline import tts_pipeline

    real_cooldown = tts_pipeline.post_tts_cooldown
    tts_pipeline.post_tts_cooldown = 0.1

    runtime_state.add_mode_listener(lambda mode: modes.append((time.monotonic(), mode)))
    async_event_bus.subscribe(RESPONSE_GENERATED, on_response)
    async_event_bus.subscribe(TTS_FINISHED, on_finished)

    bus_task = asyncio.create_task(async_event_bus.start())

    try:
        router = make_router([remote("p_ok", base, ["sse-ok"])])
        pipeline = ConversationPipeline(llm_provider=router, timeout_seconds=10)

        runtime_state.set_thinking("por que a lua muda?")

        started = time.monotonic()
        await pipeline.process_text("por que a lua muda?")
        llm_done = time.monotonic()

        deadline = time.monotonic() + 5

        while time.monotonic() < deadline and runtime_state.mode != "idle":
            await asyncio.sleep(0.05)

        texts = [text for _, text in spoken]

        check(
            texts == ["Sério? Como assim?", "Eu nunca vi isso.", "Me conta tudo!"],
            f"frases faladas: {texts}",
        )
        check(spoken[0][0] < llm_done - 0.3, "1ª frase tocou antes de o LLM terminar")
        check(
            spoken[0][0] - started < 0.5, f"1ª frase em {spoken[0][0] - started:.2f}s"
        )
        check(
            len(payloads) == 1
            and payloads[0]["emotion"] == "curioso"
            and payloads[0].get("stream"),
            "um RESPONSE_GENERATED, com a emoção e o stream",
        )
        # (o TTS_FINISHED do teste anterior fica na fila do barramento)
        check(
            finished
            and finished[-1][1]
            == "Sério? Como assim? Eu nunca vi isso. Me conta tudo!",
            f"TTS_FINISHED com a resposta inteira ({finished[-1:]})",
        )

        cooldown_at = [at for at, mode in modes if mode == "cooldown"]
        check(
            cooldown_at and cooldown_at[0] > spoken[-1][0],
            "cooldown só depois da última frase",
        )
        check(runtime_state.mode == "idle", "termina em idle")
        check(
            conversation_manager.get_history()[-1]["content"] == finished[-1][1],
            "histórico = resposta inteira sem tag",
        )

        await router.aclose()

    finally:
        tts_manager.speak_parts = real_parts
        tts_pipeline.post_tts_cooldown = real_cooldown
        conversation_manager.clear()

        await async_event_bus.shutdown()
        bus_task.cancel()

        try:
            await bus_task

        except asyncio.CancelledError:
            pass


async def test_piper_speak_parts():

    print("\n[TEST] Piper em partes (aplay falso no PATH): um aplay por frase")

    import shutil as _shutil

    aplay = _shutil.which("aplay") or ""

    if "fakebin" not in aplay:
        print("  pulado: aplay falso não está no PATH (nunca tocar som)")
        return

    from cosmo.audio.tts.providers.piper_tts_provider import PiperTTSProvider
    from cosmo.interfaces.face.face_controller import face_controller

    provider = PiperTTSProvider()

    if not provider.model_path.exists():
        print("  pulado: sem modelo Piper")
        return

    played = []
    envelopes = []

    real_run = provider._run_aplay
    real_started = face_controller.speech_started

    async def spy_run(command, input_bytes=None):
        played.append((time.monotonic(), len(input_bytes or b"")))
        return await real_run(command, input_bytes=input_bytes)

    provider._run_aplay = spy_run
    face_controller.speech_started = lambda pcm, rate: envelopes.append(len(pcm))

    async def parts():
        yield "Oi, tudo bem com você?"
        await asyncio.sleep(0.3)
        yield "Eu tava olhando a janela."
        yield "Fim."

    try:
        await provider.speak_parts(parts())

    finally:
        face_controller.speech_started = real_started

    check(
        len(played) == 3 and all(size > 1000 for _, size in played),
        f"3 frases, 3 aplay ({len(played)})",
    )
    check(len(envelopes) == 3, "envelope de volume do rosto por frase")

    # Timeout na síntese de UMA frase: ela vai pelo fallback, o resto segue.
    real_synth = provider.synthesize_pcm
    fallback = []

    async def flaky_synth(text):
        if text.startswith("Eu"):
            raise RuntimeError("Timeout durante síntese Piper")
        return await real_synth(text)

    async def fake_fallback(text):
        fallback.append(text)

    provider.synthesize_pcm = flaky_synth
    provider._speak_fallback = fake_fallback
    played.clear()

    face_controller.speech_started = lambda pcm, rate: None

    try:
        await provider.speak_parts(parts())

    finally:
        face_controller.speech_started = real_started

    check(
        fallback == ["Eu tava olhando a janela."],
        f"frase com timeout foi pelo fallback ({fallback})",
    )
    check(len(played) == 2, f"as outras duas tocaram ({len(played)})")


async def main():

    server, base = start_server()

    try:
        test_tag_parser()
        test_sentences()
        await test_speech_stream_unit()
        await test_router_stream_ok(base)
        await test_router_fallback_before_first_sentence(base)
        await test_router_failure_after_first_sentence(base)
        await test_router_misc(base)
        await test_generator_history(base)
        await test_tts_stream_window()
        await test_pipeline_streaming(base)
        await test_piper_speak_parts()

    finally:
        server.shutdown()
        shutil.rmtree(_TMP_DIR, ignore_errors=True)

    print("\n[TEST] Fala em partes e emoção validadas com sucesso.")


if __name__ == "__main__":
    asyncio.run(main())
