"""
Testes do LLMRouter (F1.1-F1.4) com um servidor HTTP falso local.

    python -m cosmo.tests.test_llm_router

O comportamento do servidor falso depende do nome do modelo:
  ok-*     200 com texto
  rate-*   429 com Retry-After: 120
  gone-*   404 de modelo
  auth-*   401
  slow-*   dorme 3 s (timeout)
  boom-*   503
  empty-*  200 sem conteúdo
  daily-*  429 curto com "PerDay" no corpo (cota diária)
  acct-*   429 "free-models-per-day" (cota da conta)
  badkey400-*  400 "API key not valid" (Gemini)
  flagged-*    403 de moderação
  think-open-* / think-orphan-*  raciocínio vazando no content
GET .../models devolve uma lista falsa no formato do OpenRouter
(/orempty/: lista vazia; /orslow/: demora 1,5 s; /orgone/: inclui
um modelo que dá 404).
POST /ollama/api/chat simula o Ollama (mesmas regras por modelo).

Usa uma cópia temporária do banco (COSMO_DB_PATH), nunca o cosmo.db.
"""

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

# Banco temporário ANTES de importar qualquer módulo do Cosmo.
_REAL_DB = Path(__file__).resolve().parents[1] / "data/database/cosmo.db"
_TMP_DIR = tempfile.mkdtemp(prefix="cosmo-llm-test-")
_TMP_DB = Path(_TMP_DIR) / "cosmo.db"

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
from datetime import datetime, timedelta, timezone, UTC
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cosmo.ai.llm.budget import LLMBudget
from cosmo.ai.llm.circuit_breaker import CircuitBreakerRegistry
from cosmo.ai.llm.offline_responses import (
    TEMPLATES,
    detect_intent,
)
from cosmo.ai.llm.router import LLMRouter
from cosmo.ai.llm.types import LAYER_LOCAL, LAYER_REMOTE, LAYER_TEMPLATE
from cosmo.data.database.repositories.llm_budget_repository import LLMBudgetRepository


# =============================================================
# Servidor falso
# =============================================================

REQUESTS = Counter()
LAST_BODIES = {}

FAKE_MODELS = {
    "data": [
        {
            "id": "vendor/paid-model",
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
        },
        {
            "id": "vendor/ok-gemma:free",
            "pricing": {"prompt": "0", "completion": "0"},
            "context_length": 8192,
            "architecture": {
                "input_modalities": ["text"],
                "output_modalities": ["text"],
            },
        },
        {
            "id": "vendor/ok-llama:free",
            "pricing": {"prompt": "0", "completion": "0"},
            "context_length": 131072,
        },
        {
            "id": "vendor/ok-vision-only:free",
            "pricing": {"prompt": "0", "completion": "0"},
        },
        {
            "id": "vendor/ok-expiring:free",
            "pricing": {"prompt": "0", "completion": "0"},
            "expiration_date": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
        },
        {
            "id": "vendor/ok-expires-later:free",
            "pricing": {"prompt": "0", "completion": "0"},
            "expiration_date": (datetime.now(UTC) + timedelta(days=60))
            .date()
            .isoformat(),
        },
        {
            "id": "stealth/ok-secret:free",
            "pricing": {"prompt": "0", "completion": "0"},
        },
        {
            "id": "vendor/ok-image-out:free",
            "pricing": {"prompt": "0", "completion": "0"},
            "architecture": {
                "input_modalities": ["text"],
                "output_modalities": ["image"],
            },
        },
    ]
}


class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, body, headers=None):

        data = json.dumps(body).encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))

        for key, value in (headers or {}).items():
            self.send_header(key, value)

        self.end_headers()

        try:
            self.wfile.write(data)

        except BrokenPipeError, ConnectionResetError:
            pass

    def do_GET(self):

        REQUESTS[f"GET {self.path}"] += 1

        if self.path.split("?")[0].endswith("/models"):
            if "/orempty/" in self.path:
                self._send(200, {"data": []})
                return

            if "/orslow/" in self.path:
                time.sleep(1.5)

            if "/orgone/" in self.path:
                self._send(
                    200,
                    {
                        "data": [
                            {
                                "id": "vendor/gone-disc:free",
                                "pricing": {"prompt": "0", "completion": "0"},
                            },
                            {
                                "id": "vendor/ok-disc:free",
                                "pricing": {"prompt": "0", "completion": "0"},
                            },
                        ]
                    },
                )
                return

            self._send(200, FAKE_MODELS)
            return

        if self.path.endswith("/key"):
            self._send(
                200,
                {
                    "data": {
                        "free_model_daily_requests": {
                            "used": 7,
                            "limit": 50,
                            "remaining": 43,
                        }
                    }
                },
            )
            return

        self._send(404, {"error": "not found"})

    def do_POST(self):

        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        model = payload.get("model", "")
        model_tail = model.split("/")[-1]
        ollama = self.path.endswith("/api/chat")

        REQUESTS[model] += 1
        LAST_BODIES[model] = payload
        LAST_BODIES["_auth:" + model] = self.headers.get("Authorization")

        if model_tail.startswith("rate-"):
            self._send(
                429,
                {"error": {"message": "Rate limit exceeded"}},
                {"Retry-After": "120"},
            )
            return

        if model_tail.startswith("daily-"):
            self._send(
                429,
                {
                    "error": {
                        "message": "Quota exceeded for metric "
                        "GenerateRequestsPerDayPerProjectPerModel"
                    }
                },
                {"Retry-After": "30"},
            )
            return

        if model_tail.startswith("acct-"):
            self._send(
                429, {"error": {"message": "Rate limit exceeded: free-models-per-day"}}
            )
            return

        if model_tail.startswith("badkey400-"):
            self._send(
                400,
                {
                    "error": {
                        "message": "API key not valid. Please pass a valid API key.",
                        "status": "INVALID_ARGUMENT",
                        "reason": "API_KEY_INVALID",
                    }
                },
            )
            return

        if model_tail.startswith("flagged-"):
            self._send(
                403,
                {
                    "error": {
                        "message": "Input was flagged by moderation: "
                        "TEXTO SECRETO DO USUARIO"
                    }
                },
            )
            return

        if model_tail.startswith("think-open-"):
            self._send(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": "<think>vou pensar bastante sobre isso e"
                            }
                        }
                    ]
                },
            )
            return

        if model_tail.startswith("think-orphan-"):
            self._send(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": "raciocínio escondido</think>  Resposta final!"
                            }
                        }
                    ]
                },
            )
            return

        if model_tail.startswith("policy-"):
            self._send(
                404,
                {"error": {"message": "No endpoints found matching your data policy"}},
            )
            return

        if model_tail.startswith("gone-"):
            self._send(404, {"error": {"message": "model not found"}})
            return

        if model_tail.startswith("auth-"):
            self._send(401, {"error": {"message": "invalid api key"}})
            return

        if model_tail.startswith("boom-"):
            self._send(503, {"error": {"message": "upstream down"}})
            return

        if model_tail.startswith("slow-"):
            time.sleep(3)
            self._send(200, {"choices": [{"message": {"content": "tarde"}}]})
            return

        text = "" if model_tail.startswith("empty-") else f"resposta de {model}"

        if ollama:
            self._send(
                200,
                {
                    "model": model,
                    "message": {"role": "assistant", "content": text},
                    "prompt_eval_count": 11,
                    "eval_count": 7,
                },
            )
            return

        self._send(
            200,
            {
                "model": model,
                "choices": [{"message": {"role": "assistant", "content": text}}],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            },
        )


def start_server():

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler)
    server.daemon_threads = True

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    return server, f"http://127.0.0.1:{server.server_address[1]}"


def closed_port_url():

    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    return f"http://127.0.0.1:{port}"


# =============================================================
# Utilidades
# =============================================================


class FakeClock:
    def __init__(self):
        self.offset = 0.0

    def __call__(self):
        return time.monotonic() + self.offset

    def advance(self, seconds):
        self.offset += seconds


class MemoryDB:
    """Mesma API do Database (execute/fetchone/fetchall), em memória."""

    def __init__(self):

        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row

    def execute(self, query, params=()):
        cursor = self.connection.execute(query, params)
        self.connection.commit()
        return cursor

    def fetchone(self, query, params=()):
        return self.connection.execute(query, params).fetchone()

    def fetchall(self, query, params=()):
        return self.connection.execute(query, params).fetchall()


def make_budget(db=None, now_fn=None, **cfg):

    return LLMBudget(
        {"enabled": True, **cfg},
        repository=LLMBudgetRepository(db or MemoryDB()),
        now_fn=now_fn or (lambda: datetime.now(UTC)),
    )


def make_router(providers, clock=None, budget=None, **cfg):

    clock = clock or FakeClock()

    return LLMRouter(
        cfg={
            "temperature": 0.4,
            "max_tokens": 100,
            "total_timeout_seconds": cfg.pop("total_timeout_seconds", 10),
            "local_reserve_seconds": cfg.pop("local_reserve_seconds", 3),
            "min_attempt_seconds": cfg.pop("min_attempt_seconds", 0.3),
            "max_attempts_per_request": cfg.pop("max_attempts_per_request", 6),
            "providers": providers,
            **cfg,
        },
        budget=budget or make_budget(),
        breakers=CircuitBreakerRegistry(
            {
                "rate_limit_default_seconds": 60,
                "failure_base_seconds": 15,
                "failure_max_seconds": 600,
                "network_max_seconds": 60,
            },
            clock=clock,
        ),
        clock=clock,
    )


def remote(name, base, models, **extra):

    return {
        "name": name,
        "type": "openai_compatible",
        "base_url": f"{base}/{name}/v1",
        "api_key_env": f"FAKE_KEY_{name.upper()}",
        "models": models,
        "timeout": extra.pop("timeout", 2),
        "max_models_per_request": extra.pop("max_models_per_request", 4),
        **extra,
    }


def local(base, models, **extra):

    return {
        "name": "ollama-fake",
        "type": "ollama",
        "local": True,
        "base_url": f"{base}/ollama",
        "models": models,
        "timeout": extra.pop("timeout", 2),
        "max_tokens": 40,
        "compact_prompt": True,
        "history_messages": 2,
        "system_prompt": "PROMPT CURTO",
        **extra,
    }


MESSAGES = [
    {"role": "system", "content": "PROMPT LONGO DA PERSONA " * 20},
    {"role": "system", "content": "MEMÓRIAS RELEVANTES: ..."},
    {"role": "user", "content": "pergunta antiga 1"},
    {"role": "assistant", "content": "resposta antiga 1"},
    {"role": "user", "content": "pergunta antiga 2"},
    {"role": "assistant", "content": "resposta antiga 2"},
    {"role": "user", "content": "por que o céu é azul?"},
]


def set_keys(*names):

    for name in names:
        os.environ[f"FAKE_KEY_{name.upper()}"] = f"chave-{name}"


def check(condition, message):

    if not condition:
        raise AssertionError(message)

    print(f"  ok: {message}")


# =============================================================
# Testes
# =============================================================


async def test_chain_order_and_model_gone(base):

    print("\n[TEST] ordem da cadeia, provider sem chave, 404 de modelo")

    REQUESTS.clear()
    os.environ.pop("FAKE_KEY_NOKEY", None)
    set_keys("prov_b")

    router = make_router(
        [
            remote("nokey", base, ["ok-never"]),
            remote("prov_b", base, ["gone-1", "ok-2"]),
        ]
    )

    result = await router.generate(MESSAGES)

    check(result.layer == LAYER_REMOTE, "respondeu na camada remota")
    check(result.provider == "prov_b", "provider sem chave foi pulado")
    check(result.model == "ok-2", "404 pulou para o próximo modelo")
    check(REQUESTS["ok-never"] == 0, "nenhum pedido ao provider sem chave")
    check(result.total_tokens == 15, "tokens repassados")
    check(
        LAST_BODIES["_auth:ok-2"] == "Bearer chave-prov_b",
        "chave enviada no Authorization",
    )

    result = await router.generate(MESSAGES)

    check(REQUESTS["gone-1"] == 1, "modelo 404 desativado (não foi tentado de novo)")
    check(REQUESTS["ok-2"] == 2, "segundo pedido foi direto ao modelo bom")

    state = router.status()["providers"][1]["model_breakers"]["gone-1"]["state"]
    check(state == "disabled", "status mostra o modelo como desativado")


async def test_rate_limit_retry_after(base):

    print("\n[TEST] 429 com Retry-After")

    REQUESTS.clear()
    set_keys("rl")

    clock = FakeClock()
    router = make_router([remote("rl", base, ["rate-1", "ok-rl"])], clock=clock)

    result = await router.generate(MESSAGES)

    check(result.model == "ok-rl", "429 pulou para o próximo modelo")

    snap = router.breakers.snapshot()["rl/rate-1"]

    check(snap["state"] == "cooling", "modelo com 429 ficou frio")
    check(115 <= snap["remaining_seconds"] <= 120, "frio pelo Retry-After (120 s)")

    await router.generate(MESSAGES)

    check(REQUESTS["rate-1"] == 1, "durante o frio o modelo não é tentado")

    clock.advance(121)

    await router.generate(MESSAGES)

    check(REQUESTS["rate-1"] == 2, "depois do Retry-After o modelo volta a ser tentado")


async def test_auth_disables_provider(base):

    print("\n[TEST] 401 desativa o provider até reiniciar")

    REQUESTS.clear()
    set_keys("badkey", "good")

    clock = FakeClock()
    router = make_router(
        [
            remote("badkey", base, ["auth-1", "auth-2"]),
            remote("good", base, ["ok-good"]),
        ],
        clock=clock,
    )

    result = await router.generate(MESSAGES)

    check(result.provider == "good", "caiu para o próximo provider")
    check(REQUESTS["auth-2"] == 0, "não tentou outros modelos com a chave recusada")

    clock.advance(10**6)

    await router.generate(MESSAGES)

    check(REQUESTS["auth-1"] == 1, "provider com 401 continua desativado")
    check(
        router.breakers.snapshot()["badkey"]["state"] == "disabled",
        "status mostra o provider desativado",
    )


async def test_network_backoff():

    print("\n[TEST] erro de rede: frio crescente")

    set_keys("down")

    clock = FakeClock()
    router = make_router(
        [
            {
                "name": "down",
                "type": "openai_compatible",
                "base_url": closed_port_url() + "/v1",
                "api_key_env": "FAKE_KEY_DOWN",
                "models": ["ok-a", "ok-b"],
                "timeout": 2,
            }
        ],
        clock=clock,
    )

    result = await router.generate(MESSAGES)

    check(result.layer == LAYER_TEMPLATE, "sem provider: template")
    check(len(result.attempts) == 1, "rede caiu: não tentou o segundo modelo")

    first = router.breakers.snapshot()["down"]["remaining_seconds"]

    check(14 <= first <= 15, "primeiro frio de 15 s")

    clock.advance(16)

    await router.generate(MESSAGES)

    second = router.breakers.snapshot()["down"]["remaining_seconds"]

    check(29 <= second <= 30, "segundo frio dobrou para 30 s")


async def test_timeout_and_5xx(base):

    print("\n[TEST] timeout e 5xx")

    REQUESTS.clear()
    set_keys("slowp", "boomp", "okp")

    router = make_router(
        [
            remote("slowp", base, ["slow-1"], timeout=0.5),
            remote("boomp", base, ["boom-1"]),
            remote("okp", base, ["ok-p"]),
        ]
    )

    started = time.monotonic()
    result = await router.generate(MESSAGES)
    elapsed = time.monotonic() - started

    check(result.model == "ok-p", "timeout e 503 caíram para o próximo")
    check(elapsed < 2.0, f"timeout por tentativa respeitado ({elapsed:.2f}s)")

    snap = router.breakers.snapshot()

    check(snap["slowp"]["state"] == "cooling", "timeout deixou o provider frio")
    check(snap["boomp"]["state"] == "cooling", "503 deixou o provider frio")

    await router.generate(MESSAGES)

    check(REQUESTS["boom-1"] == 1, "provider com 503 não foi tentado no frio")


async def test_total_budget_respected(base):

    print("\n[TEST] orçamento total de tempo")

    set_keys("s1", "s2", "s3")

    router = make_router(
        [
            remote("s1", base, ["slow-a"], timeout=1.0),
            remote("s2", base, ["slow-b"], timeout=1.0),
            remote("s3", base, ["slow-c"], timeout=1.0),
        ],
        total_timeout_seconds=1.6,
        min_attempt_seconds=0.3,
    )

    started = time.monotonic()
    result = await router.generate(MESSAGES)
    elapsed = time.monotonic() - started

    check(result.layer == LAYER_TEMPLATE, "estourou o orçamento: template")
    check(elapsed < 2.4, f"respondeu dentro do orçamento ({elapsed:.2f}s)")
    check(len(result.attempts) == 2, "terceira tentativa não coube no orçamento")


async def test_budget_limits_and_reset(base):

    print("\n[TEST] orçamento diário com reset")

    REQUESTS.clear()
    set_keys("cap", "spare")

    now = [datetime(2026, 12, 5, 23, 0, tzinfo=UTC)]
    db = MemoryDB()

    def now_fn():
        return now[0]

    budget = make_budget(db=db, now_fn=now_fn, reserve_for_chat_percent=50)

    providers = [
        remote(
            "cap",
            base,
            [{"name": "ok-cap", "daily_requests": 100}],
            reset_timezone="UTC",
            limits={"daily_requests": 4},
        ),
        remote("spare", base, ["ok-spare"]),
    ]

    router = make_router(providers, budget=budget)

    # purpose != chat: só 50% do limite (2 de 4).
    for _ in range(3):
        await router.generate(MESSAGES, purpose="proactive")

    check(REQUESTS["ok-cap"] == 2, "proatividade parou na reserva da conversa (2/4)")

    for _ in range(3):
        await router.generate(MESSAGES, purpose="chat")

    check(REQUESTS["ok-cap"] == 4, "conversa usou o resto da cota (4/4)")
    check(REQUESTS["ok-spare"] == 2, "cota esgotada: caiu para o próximo")

    snap = budget.snapshot()["cap"]

    check(snap["requests"] == 4 and snap["exhausted"], "resumo mostra a cota esgotada")
    check(snap["by_purpose"] == {"proactive": 2, "chat": 2}, "contagem por finalidade")

    # Persistência: um orçamento novo no mesmo banco lê o uso do dia.
    budget2 = make_budget(db=db, now_fn=now_fn)
    budget2.register_provider("cap", "UTC", {"daily_requests": 4})

    check(budget2.check("cap", None) is not None, "uso persistido no SQLite")

    now[0] = now[0] + timedelta(hours=1, minutes=1)

    result = await router.generate(MESSAGES)

    check(result.provider == "cap", "depois da meia-noite UTC a cota zerou")
    check(budget.snapshot()["cap"]["requests"] == 1, "contador do dia novo")

    # Reset em outro fuso (ex.: Gemini no horário do Pacífico).
    budget3 = make_budget(now_fn=lambda: datetime(2026, 12, 6, 7, 30, tzinfo=UTC))
    budget3.register_provider("gem", "America/Los_Angeles", {})

    check(budget3.day_key("gem") == "2026-12-05", "dia do Pacífico (ainda dia 5)")
    check(
        abs(budget3.seconds_until_reset("gem") - 30 * 60) < 1,
        "reset do Pacífico em 30 min (08:00 UTC)",
    )


async def test_openrouter_discovery(base):

    print("\n[TEST] descoberta de modelos :free (OpenRouter falso)")

    REQUESTS.clear()
    set_keys("orfake")

    router = make_router(
        [
            remote(
                "orfake",
                base,
                ["vendor/gone-retired:free", "vendor/ok-llama:free"],
                discovery={
                    "enabled": True,
                    "url": "${base}/models?max_price=0",
                    "ttl_hours": 6,
                    "max_models": 8,
                    "prefer": ["gemma"],
                    "exclude": ["vision", "stealth/"],
                    "min_expiration_days": 7,
                },
                quota_url="${base}/key",
                limits={"daily_requests": 50},
            ),
        ]
    )

    models = await router.providers[0].candidate_models()

    check(
        "vendor/gone-retired:free" not in models,
        "modelo retirado (fora da lista) pulado",
    )
    check("vendor/paid-model" not in models, "modelo pago filtrado")
    check("vendor/ok-vision-only:free" not in models, "exclude aplicado")
    check(
        "vendor/ok-image-out:free" not in models, "modelo sem saída de texto filtrado"
    )
    check(models[0] == "vendor/ok-llama:free", "configurado vem primeiro")
    check(
        models[1] == "vendor/ok-gemma:free", "descoberto preferido (prefer) em seguida"
    )
    check(
        "vendor/ok-expiring:free" not in models, "modelo que expira em 2 dias filtrado"
    )
    check(
        "vendor/ok-expires-later:free" in models, "modelo que expira em 60 dias mantido"
    )
    check("stealth/ok-secret:free" not in models, "stealth/ excluído")
    check(
        REQUESTS["GET /orfake/v1/models?max_price=0"] == 1,
        "URL de descoberta com max_price=0",
    )

    await router.refresh_quota(router.providers[0])

    check(
        router.budget.snapshot()["orfake"]["requests"] == 7,
        "cota informada pelo provider (/key) sincronizou o orçamento",
    )
    check(
        router.status()["providers"][0]["provider_quota"]["remaining"] == 43,
        "status mostra a cota do provider",
    )

    result = await router.generate(MESSAGES)

    check(result.model == "vendor/ok-llama:free", "respondeu com o candidato válido")
    check(
        REQUESTS["vendor/gone-retired:free"] == 0, "nenhuma chamada ao modelo retirado"
    )

    await router.generate(MESSAGES)

    gets = sum(
        v for k, v in REQUESTS.items() if k.startswith("GET ") and "/models" in k
    )

    check(gets == 1, "lista de modelos cacheada (1 GET só)")

    # 404 de um modelo descoberto invalida o cache da lista.
    provider = router.providers[0]
    provider.on_model_gone("vendor/ok-llama:free")
    await provider.candidate_models()

    gets = sum(
        v for k, v in REQUESTS.items() if k.startswith("GET ") and "/models" in k
    )

    check(gets == 2, "404 invalidou o cache da descoberta")


async def test_extras_env_policy(base):

    print("\n[TEST] extra_body por modelo, ${VAR} na base_url, 404 de política")

    from cosmo.ai.llm.providers.base import parse_duration, parse_retry_after

    REQUESTS.clear()
    set_keys("cf", "pol", "priv")
    os.environ.pop("FAKE_ACCOUNT", None)

    providers = [
        {
            "name": "cf",
            "type": "openai_compatible",
            "base_url": base + "/acc/${FAKE_ACCOUNT}/v1",
            "api_key_env": "FAKE_KEY_CF",
            "models": ["ok-cf"],
            "timeout": 2,
        },
        remote("pol", base, ["policy-1", "policy-2"]),
        remote(
            "priv",
            base,
            [
                {"name": "ok-priv", "extra_body": {"reasoning_effort": "low"}},
            ],
            extra_body={"reasoning_effort": "high", "top_p": 0.9},
            drop_system_prefixes=["MEMÓRIAS RELEVANTES"],
        ),
    ]

    router = make_router(providers)

    check(
        router.providers[0].missing_env() == ["FAKE_ACCOUNT"],
        "variável da base_url ausente detectada",
    )

    result = await router.generate(MESSAGES)

    check(REQUESTS["ok-cf"] == 0, "provider com ${VAR} ausente foi pulado")
    check(result.provider == "priv", "respondeu o provider seguinte")
    check(REQUESTS["policy-2"] == 0, "404 de política: não tentou os outros modelos")
    check(
        router.breakers.snapshot()["pol"]["state"] == "cooling",
        "404 de política deixou o provider em espera",
    )

    body = LAST_BODIES["ok-priv"]

    check(
        body["reasoning_effort"] == "low", "extra_body do modelo sobrepõe o do provider"
    )
    check(body["top_p"] == 0.9, "extra_body do provider aplicado")
    check(
        not any("MEMÓRIAS" in m["content"] for m in body["messages"]),
        "memórias não enviadas ao provider com drop_system_prefixes",
    )

    os.environ["FAKE_ACCOUNT"] = "abc123"

    check(
        router.providers[0].base_url.endswith("/acc/abc123/v1"),
        "${VAR} interpolada na base_url",
    )

    result = await router.generate(MESSAGES)

    check(result.provider == "cf", "com a variável presente o provider entra na cadeia")

    check(parse_duration("2m59.56s") == 179.56, "duração estilo Groq (2m59.56s)")
    check(parse_duration("250ms") == 0.25, "duração em ms")
    check(
        parse_retry_after({"x-ratelimit-reset-requests": "7.5s"}) == 7.5,
        "x-ratelimit-reset-requests usado sem Retry-After",
    )
    check(
        parse_retry_after({}, '{"retryDelay": "31s"}') == 31.0,
        "retryDelay do Gemini no corpo",
    )


async def test_local_fallback(base):

    print("\n[TEST] fallback local (Ollama falso) com prompt curto")

    REQUESTS.clear()
    set_keys("deadp")

    router = make_router(
        [
            remote("deadp", base, ["boom-x"]),
            local(base, ["qwen-ok"]),
        ]
    )

    result = await router.generate(MESSAGES)

    check(result.layer == LAYER_LOCAL, "camada local respondeu")
    check(result.provider == "ollama-fake", "provider local")
    check(result.total_tokens == 18, "tokens do Ollama somados")

    body = LAST_BODIES["qwen-ok"]

    check(
        body["messages"][0]["content"] == "PROMPT CURTO",
        "prompt curto no lugar da persona",
    )
    check(
        len(body["messages"]) == 4, "só as últimas mensagens (2 de histórico + atual)"
    )
    check(
        body["messages"][-1]["content"] == "por que o céu é azul?",
        "pergunta atual mantida",
    )
    check(body["options"]["num_predict"] == 40, "max_tokens baixo (num_predict)")


async def test_local_prompt_source(base):

    print("\n[TEST] prompt compacto vindo da persona (system_prompt_source)")

    from cosmo.ai.llm.prompt_sources import (
        register_system_prompt_source,
        unregister_system_prompt_source,
    )

    set_keys("deadps")

    cfg = local(base, ["qwen-ok"], system_prompt_source="persona_teste")
    cfg.pop("system_prompt")

    router = make_router([remote("deadps", base, ["boom-ps"]), cfg])

    register_system_prompt_source("persona_teste", lambda: "PROMPT DA PERSONA")

    try:
        result = await router.generate(MESSAGES)

        check(result.layer == LAYER_LOCAL, "camada local respondeu")
        check(
            LAST_BODIES["qwen-ok"]["messages"][0]["content"] == "PROMPT DA PERSONA",
            "prompt compacto gerado pela fonte registrada",
        )

        def boom():
            raise RuntimeError("falha na fonte")

        register_system_prompt_source("persona_teste", boom)

        await router.generate(MESSAGES)

        check(
            LAST_BODIES["qwen-ok"]["messages"][0]["content"] == MESSAGES[0]["content"],
            "fonte com falha: usa o primeiro system da conversa",
        )

        # Finalidade especial (ex.: futura proatividade): fonte compacta
        # própria; sem fonte para a finalidade, mantém o system original.
        register_system_prompt_source("persona_teste", lambda: "PROMPT DA PERSONA")
        register_system_prompt_source(
            "confirmacao_teste", lambda: "PROMPT DE PROATIVIDADE"
        )

        confirm_messages = [
            {"role": "system", "content": "TAREFA: PUXAR ASSUNTO"},
            {"role": "user", "content": "contexto da proatividade"},
        ]

        cfg_purpose = local(
            base,
            ["qwen-ok"],
            system_prompt_source="persona_teste",
            system_prompt_sources={"proactive": "confirmacao_teste"},
        )
        cfg_purpose.pop("system_prompt")

        router = make_router([cfg_purpose])

        await router.generate(confirm_messages, purpose="proactive")

        check(
            LAST_BODIES["qwen-ok"]["messages"][0]["content"]
            == "PROMPT DE PROATIVIDADE",
            "finalidade especial no modelo local usa a sua fonte compacta",
        )

        await router.generate(MESSAGES)

        check(
            LAST_BODIES["qwen-ok"]["messages"][0]["content"] == "PROMPT DA PERSONA",
            "conversa comum continua com o compacto da persona",
        )

        cfg_plain = local(base, ["qwen-ok"], system_prompt_source="persona_teste")
        cfg_plain.pop("system_prompt")

        router = make_router([cfg_plain])

        await router.generate(confirm_messages, purpose="proactive")

        check(
            LAST_BODIES["qwen-ok"]["messages"][0]["content"] == "TAREFA: PUXAR ASSUNTO",
            "finalidade especial sem fonte própria mantém o system original",
        )

    finally:
        unregister_system_prompt_source("persona_teste")
        unregister_system_prompt_source("confirmacao_teste")

    from cosmo.core.config.settings_manager import config

    local_cfg = [
        provider for provider in config.get("llm")["providers"] if provider.get("local")
    ][0]

    check(
        local_cfg.get("system_prompt_source") == "persona_compact"
        and not local_cfg.get("system_prompt"),
        "settings: ollama-local usa a persona (sem texto próprio)",
    )

    from cosmo.ai.llm.prompt_sources import resolve_system_prompt_source
    from cosmo.cognition.response.response_generator import response_generator

    compact = resolve_system_prompt_source("persona_compact")

    check(
        compact == response_generator.build_compact_prompt()
        and compact.startswith("Você é o Cosmo"),
        "ResponseGenerator registra o prompt compacto da persona",
    )

    check(
        not local_cfg.get("system_prompt_sources")
        and resolve_system_prompt_source("persona_confirmation_compact") is None,
        "confirmação de personalidade removida (sem fonte nem config)",
    )


async def test_template_final(base):

    print("\n[TEST] template final quando tudo falha")

    set_keys("deadq")

    router = make_router(
        [
            remote("deadq", base, ["boom-y"]),
            local(base, ["boom-local"]),
        ]
    )

    result = await router.generate(MESSAGES)

    check(result.layer == LAYER_TEMPLATE, "camada template")
    check(result.text in TEMPLATES["slow"], "pergunta comum: template 'cabeça lenta'")

    greeting = await router.generate(
        [{"role": "user", "content": "oi cosmo, tudo bem?"}]
    )
    check(greeting.text in TEMPLATES["greeting"], "saudação")

    bye = await router.generate([{"role": "user", "content": "tchau, até amanhã"}])
    check(bye.text in TEMPLATES["farewell"], "despedida")

    huh = await router.generate([{"role": "user", "content": "hã"}])
    check(huh.text in TEMPLATES["not_understood"], "não entendi")

    check(detect_intent("boa noite") == "greeting", "boa noite = saudação")
    check(
        detect_intent("oi, me explica como funciona um vulcão por favor") == "slow",
        "frase longa com 'oi' não é saudação",
    )

    forbidden = ("erro", "conex", "técnic", "sistema", "robô", "máquina", "process")

    for intent, options in TEMPLATES.items():
        for option in options:
            lowered = option.lower()
            for word in forbidden:
                if word in lowered:
                    raise AssertionError(f"template proibido ({word}): {option}")

    print("  ok: nenhum template fala de erro/conexão/máquina")

    texts = {
        (
            await router.generate([{"role": "user", "content": "me conta uma coisa"}])
        ).text
        for _ in range(8)
    }

    check(len(texts) > 1, "variações sorteadas")


async def test_pipeline_uses_router(base):

    print("\n[TEST] ConversationPipeline com o roteador")

    from cosmo.cognition.conversation.conversation_pipeline import ConversationPipeline
    from cosmo.cognition.conversation.conversation_manager import conversation_manager

    class Capturing(ConversationPipeline):
        def __init__(self, router):
            super().__init__(llm_provider=router, timeout_seconds=5)
            self.responses = []

        async def _emit_response(
            self, response_text, source_text, emotion=None, stream=None
        ):
            # F1.5: com llm.streaming, a fala chega como SpeechStream
            # (o texto inteiro fica em stream.text).
            self.responses.append(stream if stream is not None else response_text)

        async def process_text(self, text):
            await super().process_text(text)
            self.responses = [
                getattr(item, "text", item) if not isinstance(item, str) else item
                for item in self.responses
            ]

    from cosmo.data.database.database import db

    check(Path(db.path) == _TMP_DB, "pipeline usa o banco temporário, não o cosmo.db")

    set_keys("pipe_ok", "pipe_dead")

    conversation_manager.clear()

    ok_pipeline = Capturing(make_router([remote("pipe_ok", base, ["ok-pipe"])]))

    await ok_pipeline.process_text("me explique como funcionam os buracos negros")

    check(
        ok_pipeline.responses == ["resposta de ok-pipe"],
        "pipeline usou o texto do LLMResult",
    )

    dead_pipeline = Capturing(make_router([remote("pipe_dead", base, ["boom-pipe"])]))

    await dead_pipeline.process_text("me explique como funcionam os buracos negros")

    check(
        dead_pipeline.responses[0] in TEMPLATES["slow"],
        "tudo falhou: pipeline falou um template, não erro técnico",
    )

    conversation_manager.clear()


async def test_review_fixes_errors(base):

    print(
        "\n[TEST] revisão: 429 diário, cota da conta, 400 de chave, moderação, <think>"
    )

    from cosmo.ai.llm.providers.base import clean_text
    from cosmo.ai.llm.types import ProviderError, mask_secrets

    REQUESTS.clear()
    set_keys("gem", "acct", "g400", "mod", "thk", "fine")

    now = [datetime(2026, 12, 5, 20, 0, tzinfo=UTC)]
    budget = make_budget(now_fn=lambda: now[0])

    router = make_router(
        [
            remote(
                "gem",
                base,
                ["daily-1", "ok-gem"],
                reset_timezone="America/Los_Angeles",
                daily_quota_markers=["perday"],
            ),
        ],
        budget=budget,
    )

    result = await router.generate(MESSAGES)

    check(result.model == "ok-gem", "429 diário: próximo modelo do mesmo provider")

    remaining = router.breakers.snapshot()["gem/daily-1"]["remaining_seconds"]
    expected = budget.seconds_until_reset("gem")

    check(
        abs(remaining - expected) < 5 and remaining > 30,
        f"429 diário espera até o reset do Pacífico ({remaining:.0f}s), não 30 s",
    )

    router = make_router(
        [
            remote(
                "acct",
                base,
                ["acct-1", "ok-acct"],
                provider_scope_markers=["free-models-per-day"],
            ),
            remote("fine", base, ["ok-fine"]),
        ]
    )

    result = await router.generate(MESSAGES)

    check(result.provider == "fine", "cota da conta: pulou o provider inteiro")
    check(
        REQUESTS["ok-acct"] == 0, "nenhum outro modelo do provider sem cota foi tentado"
    )
    check(
        router.breakers.snapshot()["acct"]["state"] == "cooling",
        "provider_scope_markers esfriou o provider",
    )

    router = make_router(
        [
            remote("g400", base, ["badkey400-1"]),
            remote("mod", base, ["flagged-1", "ok-mod-2"]),
            remote("fine", base, ["ok-fine"]),
        ]
    )

    result = await router.generate(MESSAGES)

    snap = router.breakers.snapshot()

    check(
        snap["g400"]["state"] == "disabled", "400 'API key not valid' = chave inválida"
    )
    check(result.provider == "fine", "moderação: seguiu para o próximo provider")
    check(
        REQUESTS["ok-mod-2"] == 0,
        "moderação: não insistiu em outro modelo do mesmo provider",
    )
    check(
        "mod" not in snap and "mod/flagged-1" not in snap,
        "moderação não esfria nem desativa o provider",
    )
    check(
        all("SECRETO" not in str(v.get("last_error")) for v in snap.values()),
        "texto recusado pela moderação não aparece em last_error",
    )

    router = make_router(
        [
            remote("thk", base, ["think-open-1", "think-orphan-2"]),
        ]
    )

    result = await router.generate(MESSAGES)

    check(result.text == "Resposta final!", "</think> órfão: só o que vem depois")
    check(
        REQUESTS["think-open-1"] == 1,
        "<think> sem fechamento virou falha e passou adiante",
    )

    check(clean_text("<think>a</think>Oi") == "Oi", "bloco <think> fechado removido")
    check(
        clean_text("Oi! <think>pensando") == "Oi!",
        "<think> sem fechamento corta o resto",
    )
    check(clean_text("pensei</think>Oi") == "Oi", "</think> órfão corta o começo")
    check(clean_text("<think>só pensando") == "", "só raciocínio = vazio")

    error = ProviderError(
        "auth", "falha Bearer abc.def sk-or-123 gsk_456 AIzaSy789 fim"
    )

    check(
        "abc" not in str(error)
        and "sk-or" not in str(error)
        and "gsk_" not in str(error)
        and "AIza" not in str(error),
        "segredos mascarados no ProviderError",
    )
    check(mask_secrets("x Bearer tok y") == "x *** y", "mask_secrets")


async def test_review_fixes_discovery(base):

    print(
        "\n[TEST] revisão: descoberta vazia, cancelada, lenta e 404 pelo caminho real"
    )

    REQUESTS.clear()
    set_keys("orempty", "orslow", "orgone", "orcancel")

    discovery = {"enabled": True, "timeout": 3, "retry_minutes": 10}

    router = make_router(
        [
            remote("orempty", base, ["ok-cfg"], discovery=dict(discovery)),
        ]
    )

    result = await router.generate(MESSAGES)
    provider = router.providers[0]

    check(result.model == "ok-cfg", "lista vazia: usou os modelos configurados")
    check(provider._discovered is None, "lista vazia não virou cache válido")
    check(provider._discovery_failed_at > 0, "lista vazia contou como falha")

    await router.generate(MESSAGES)

    check(
        REQUESTS["GET /orempty/v1/models"] == 1,
        "depois da falha espera retry_minutes (sem novo GET)",
    )

    # Descoberta lenta: o pedido desiste de esperar, a task segue.
    router = make_router(
        [remote("orslow", base, ["ok-slowcfg"], discovery=dict(discovery))],
        discovery_wait_seconds=0.3,
    )

    started = time.monotonic()
    result = await router.generate(MESSAGES)
    elapsed = time.monotonic() - started
    provider = router.providers[0]

    check(
        result.model == "ok-slowcfg", "descoberta lenta: respondeu com os configurados"
    )
    check(elapsed < 1.0, f"pedido não esperou a descoberta inteira ({elapsed:.2f}s)")
    check(provider._discovery_failed_at == 0, "espera do pedido não marcou falha")

    await asyncio.sleep(1.6)

    models = await provider.candidate_models()

    check(provider._discovered is not None, "task de fundo terminou a descoberta")
    check(
        "vendor/ok-llama:free" in models,
        "lista descoberta disponível no pedido seguinte",
    )
    check(
        REQUESTS["GET /orslow/v1/models"] == 1, "descoberta única (sem GET duplicado)"
    )

    # Descoberta cancelada (ex.: shutdown): conta como falha.
    router = make_router(
        [
            remote(
                "orcancel",
                base.replace("127.0.0.1", "127.0.0.1"),
                ["ok-c"],
                discovery=dict(discovery),
            ),
        ]
    )
    provider = router.providers[0]
    provider.base_url_template = base + "/orslow/v1"

    waiter = asyncio.create_task(provider.candidate_models())
    await asyncio.sleep(0.2)
    provider._discovery_task.cancel()

    try:
        await waiter

    except asyncio.CancelledError:
        pass

    check(provider._discovery_failed_at > 0, "cancelamento marcou falha")
    check(provider._discovery_error == "cancelada", "motivo: cancelada")
    check(provider._discovered is None, "cancelamento não gerou cache")

    # 404 de modelo descoberto pelo caminho real.
    REQUESTS.clear()

    router = make_router(
        [
            remote("orgone", base, [], discovery=dict(discovery)),
        ]
    )

    result = await router.generate(MESSAGES)

    check(
        result.model == "vendor/ok-disc:free",
        "404 do modelo descoberto pulou para o próximo",
    )
    check(
        router.breakers.snapshot()["orgone/vendor/gone-disc:free"]["state"]
        == "disabled",
        "modelo descoberto com 404 desativado",
    )

    await router.generate(MESSAGES)

    check(
        REQUESTS["GET /orgone/v1/models"] == 2,
        "404 invalidou o cache (nova descoberta)",
    )
    check(
        REQUESTS["vendor/gone-disc:free"] == 1, "modelo com 404 não foi tentado de novo"
    )


async def test_review_fixes_budget_and_misc(base):

    print("\n[TEST] revisão: orçamento, rede, retry-after, despedida, horário de verão")

    from cosmo.ai.llm.providers.base import parse_retry_after

    REQUESTS.clear()
    set_keys("prot", "tmo", "netdown", "netok", "hist", "histsep")

    # Finalidade protegida configurável (o padrão protege só "chat").
    budget = make_budget(
        reserve_for_chat_percent=50, protected_purposes=["chat", "lembrete"]
    )
    router = make_router(
        [remote("prot", base, ["ok-prot"], limits={"daily_requests": 2})], budget=budget
    )

    await router.generate(MESSAGES, purpose="lembrete")
    await router.generate(MESSAGES, purpose="lembrete")

    check(REQUESTS["ok-prot"] == 2, "finalidade protegida usa a cota inteira")

    check(
        make_budget().protected_purposes == {"chat"},
        "padrão: só a conversa é protegida (confirmação de personalidade removida)",
    )

    budget = make_budget()
    router = make_router(
        [
            remote("tmo", base, ["slow-t"], timeout=0.4),
            {
                "name": "netdown",
                "type": "openai_compatible",
                "base_url": closed_port_url() + "/v1",
                "api_key_env": "FAKE_KEY_NETDOWN",
                "models": ["ok-x"],
                "timeout": 1,
            },
            remote("netok", base, ["ok-net"]),
        ],
        budget=budget,
    )

    snap_before = router.breakers.snapshot()
    await router.generate(MESSAGES)

    usage = budget.snapshot()

    check(
        usage["tmo"]["requests"] == 1, "timeout depois de conectar contou no orçamento"
    )
    check(usage["netdown"]["requests"] == 0, "falha de conexão não contou")
    check(
        router.breakers.snapshot().get("netdown", {}).get("state") == "ok",
        "sucesso remoto zerou o breaker de rede dos outros",
    )
    check(snap_before == {}, "sem breakers antes")

    # Teto do frio de rede (60 s).
    clock = FakeClock()
    lone = make_router(
        [
            {
                "name": "netdown",
                "type": "openai_compatible",
                "base_url": closed_port_url() + "/v1",
                "api_key_env": "FAKE_KEY_NETDOWN",
                "models": ["ok-x"],
                "timeout": 1,
            }
        ],
        clock=clock,
    )

    for _ in range(5):
        await lone.generate(MESSAGES)
        clock.advance(700)

    await lone.generate(MESSAGES)

    check(
        lone.breakers.snapshot()["netdown"]["remaining_seconds"] <= 60,
        "frio de rede limitado a 60 s",
    )

    # drop_history
    router = make_router([remote("hist", base, ["ok-hist"], drop_history=True)])
    await router.generate(MESSAGES)
    roles = [m["role"] for m in LAST_BODIES["ok-hist"]["messages"]]

    check(roles == ["system", "user"], "drop_history: só system + fala atual")

    merged = LAST_BODIES["ok-hist"]["messages"][0]["content"]

    check(
        merged.startswith("PROMPT LONGO DA PERSONA")
        and "MEMÓRIAS RELEVANTES" in merged,
        "system do início juntados num só (persona primeiro, memórias depois)",
    )

    router = make_router(
        [remote("histsep", base, ["ok-histsep"], merge_system_messages=False)]
    )
    await router.generate(MESSAGES)
    roles = [m["role"] for m in LAST_BODIES["ok-histsep"]["messages"]]

    check(
        roles[:2] == ["system", "system"],
        "merge_system_messages: false mantém separados",
    )

    # parse_retry_after
    check(
        parse_retry_after({"retry-after": "-5"}) == 0.0, "Retry-After negativo vira 0"
    )
    check(parse_retry_after({"retry-after": "inf"}) is None, "Retry-After inf ignorado")
    check(parse_retry_after({"retry-after": "nan"}) is None, "Retry-After nan ignorado")

    from email.utils import format_datetime

    future = format_datetime(datetime.now(UTC) + timedelta(seconds=90), usegmt=True)
    value = parse_retry_after({"retry-after": future})

    check(
        value is not None and 80 <= value <= 91, f"Retry-After em data HTTP ({value})"
    )

    past = format_datetime(datetime.now(UTC) - timedelta(seconds=90), usegmt=True)

    check(
        parse_retry_after({"retry-after": past}) == 0.0, "data HTTP no passado vira 0"
    )

    # Despedida
    check(detect_intent("fui") == "farewell", "'fui' sozinho é despedida")
    check(detect_intent("falou, cosmo") == "farewell", "'falou, cosmo' é despedida")
    check(
        detect_intent("eu fui no parque e o moço falou comigo") == "slow",
        "'fui'/'falou' em frase longa não é despedida",
    )

    # Horário de verão (fim do PDT em 01/11/2026).
    budget = make_budget(now_fn=lambda: datetime(2026, 11, 1, 7, 30, tzinfo=UTC))
    budget.register_provider("la", "America/Los_Angeles", {})

    check(
        abs(budget.seconds_until_reset("la") - 24.5 * 3600) < 1,
        "reset no dia da troca de horário: 24,5 h (conta em UTC)",
    )


async def test_local_reserve_production_config(base):

    print("\n[TEST] reserva local com a config de produção")

    from cosmo.core.config.settings_manager import config

    llm = config.get("llm")

    check(
        (
            llm["total_timeout_seconds"],
            llm["local_reserve_seconds"],
            llm["max_attempts_per_request"],
        )
        == (24, 12, 8),
        "config de produção: 24 s / 12 s / 8 tentativas",
    )

    set_keys("rem")

    router = make_router(
        [remote("rem", base, ["ok-rem"]), local(base, ["qwen-ok"])],
        total_timeout_seconds=llm["total_timeout_seconds"],
        local_reserve_seconds=llm["local_reserve_seconds"],
        min_attempt_seconds=llm["min_attempt_seconds"],
        max_attempts_per_request=llm["max_attempts_per_request"],
    )

    deadlines = []
    original = router._run_tier

    async def spy(
        providers,
        layer,
        messages,
        purpose,
        max_tokens,
        tier_deadline,
        attempts,
        started,
    ):
        deadlines.append((layer, round(tier_deadline - started, 1)))
        return await original(
            providers,
            layer,
            messages,
            purpose,
            max_tokens,
            tier_deadline,
            attempts,
            started,
        )

    router._run_tier = spy

    await router.generate(MESSAGES)

    check(
        deadlines[0] == ("remote", 12.0),
        f"local saudável: remotos têm 24-12 = 12 s ({deadlines[0]})",
    )

    # Modelo local desativado (404): sem reserva.
    from cosmo.ai.llm.types import ProviderError

    router.breakers.record_failure(
        "ollama-fake", "qwen-ok", ProviderError("model_gone", "x", status=404)
    )

    deadlines.clear()
    await router.generate(MESSAGES)

    check(
        deadlines[0] == ("remote", 24.0),
        f"sem modelo local utilizável: sem reserva ({deadlines[0]})",
    )


async def test_local_no_second_model_after_timeout(base):

    print("\n[TEST] Ollama: 0.5b não é tentado logo após timeout do 1.5b")

    REQUESTS.clear()
    clock = FakeClock()

    router = make_router(
        [
            local(
                base,
                ["slow-15b", "qwen-ok-05b"],
                timeout=0.5,
                failure_scope="model",
                models_after_timeout=False,
            )
        ],
        clock=clock,
    )

    result = await router.generate(MESSAGES)

    check(result.layer == LAYER_TEMPLATE, "timeout do 1.5b: template no mesmo pedido")
    check(REQUESTS["qwen-ok-05b"] == 0, "0.5b não foi tentado em sequência")

    result = await router.generate(MESSAGES)

    check(
        result.model == "qwen-ok-05b", "pedido seguinte: 1.5b em espera, 0.5b respondeu"
    )

    # 404 do 1.5b (modelo ausente): o 0.5b entra no mesmo pedido.
    REQUESTS.clear()

    router = make_router(
        [
            local(
                base,
                ["gone-15b", "qwen-ok-05b"],
                failure_scope="model",
                models_after_timeout=False,
            )
        ]
    )

    result = await router.generate(MESSAGES)

    check(result.model == "qwen-ok-05b", "404 do 1.5b: 0.5b no mesmo pedido")


async def test_burst_reaches_late_providers(base):

    print("\n[TEST] rajada de falhas rápidas ainda chega ao fim da cadeia")

    from cosmo.core.config.settings_manager import config

    REQUESTS.clear()
    set_keys("b_groq", "b_gem", "b_cf", "b_or")

    router = make_router(
        [
            remote(
                "b_groq",
                base,
                ["rate-g1", "rate-g2", "rate-g3"],
                max_models_per_request=3,
            ),
            remote("b_gem", base, ["rate-m1", "rate-m2"], max_models_per_request=2),
            remote("b_cf", base, ["boom-cf"], max_models_per_request=1),
            remote("b_or", base, ["ok-or"], max_models_per_request=3),
        ],
        max_attempts_per_request=config.get("llm", "max_attempts_per_request"),
    )

    result = await router.generate(MESSAGES)

    check(result.provider == "b_or", "6 falhas rápidas e o OpenRouter ainda respondeu")
    check(len(result.attempts) == 7, "7 tentativas dentro do limite de 8")


async def main():

    server, base = start_server()

    try:
        await test_chain_order_and_model_gone(base)
        await test_rate_limit_retry_after(base)
        await test_auth_disables_provider(base)
        await test_network_backoff()
        await test_timeout_and_5xx(base)
        await test_total_budget_respected(base)
        await test_budget_limits_and_reset(base)
        await test_openrouter_discovery(base)
        await test_extras_env_policy(base)
        await test_local_fallback(base)
        await test_local_prompt_source(base)
        await test_template_final(base)
        await test_review_fixes_errors(base)
        await test_review_fixes_discovery(base)
        await test_review_fixes_budget_and_misc(base)
        await test_local_reserve_production_config(base)
        await test_local_no_second_model_after_timeout(base)
        await test_burst_reaches_late_providers(base)
        await test_pipeline_uses_router(base)

    finally:
        server.shutdown()
        shutil.rmtree(_TMP_DIR, ignore_errors=True)

    print("\n[TEST] LLMRouter validado com sucesso.")


if __name__ == "__main__":
    asyncio.run(main())
