# cosmo/tests/test_webui_observability.py
#
# F5.9: observabilidade na WebUI (latência por etapa, card de LLM com
# cotas e fallbacks, curiosidade, últimas iniciativas) e páginas em pt-BR.
# Teste nativo do pytest, sem servidor (TestClient), som, rede ou câmera:
#   cd ~/staging-llm && ~/zenith/venv/bin/python -m pytest cosmo/tests/test_webui_observability.py

import pytest
from fastapi.testclient import TestClient

from cosmo.core.runtime.latency import STAGES, LatencyTracker


@pytest.fixture(scope="module")
def client():

    from cosmo.interfaces.webui.webui_app import app

    with TestClient(app) as test_client:
        yield test_client


# ---------------------------------------------------------------------
# Medidor de latência
# ---------------------------------------------------------------------


def test_latency_last_and_moving_average():

    tracker = LatencyTracker(window=3)

    for seconds in (1.0, 2.0, 3.0, 4.0):
        tracker.record("stt", seconds)

    stt = tracker.snapshot()["stages"]["stt"]

    assert stt["last_ms"] == 4000
    assert stt["avg_ms"] == 3000  # só as 3 últimas
    assert stt["count"] == 3

    tracker.record("stt", None)
    tracker.record("stt", -1)
    assert tracker.snapshot()["stages"]["stt"]["count"] == 3


def test_latency_mark_is_consumed_once():

    now = [10.0]
    tracker = LatencyTracker(clock=lambda: now[0])

    tracker.mark("tts")
    now[0] = 10.25
    tracker.finish("tts_first_audio", "tts")

    # 2º áudio da mesma fala não conta; sem marca, nada é medido.
    now[0] = 11.0
    tracker.finish("tts_first_audio", "tts")

    stage = tracker.snapshot()["stages"]["tts_first_audio"]
    assert stage["last_ms"] == 250 and stage["count"] == 1

    tracker.mark("tts")
    tracker.clear_mark("tts")
    tracker.finish("tts_first_audio", "tts")
    assert tracker.snapshot()["stages"]["tts_first_audio"]["count"] == 1


def test_snapshot_lists_every_stage_empty():

    stages = LatencyTracker().snapshot()["stages"]

    assert list(stages) == list(STAGES)
    assert all(
        stage["last_ms"] is None and stage["count"] == 0 for stage in stages.values()
    )


# ---------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------


def test_observability_endpoint(client):

    response = client.get("/api/observability")

    assert response.status_code == 200

    data = response.json()

    assert set(data) >= {"timestamp", "latency", "llm", "curiosity"}
    assert set(data["latency"]["stages"]) == set(STAGES)

    llm = data["llm"]
    names = [item["name"] for item in llm["providers"]]

    assert "groq" in names and "ollama-local" in names
    assert all(
        {"state", "budget", "breaker", "models"} <= set(item)
        for item in llm["providers"]
    )
    # Sem chaves no teste: os remotos aparecem como "sem chave".
    states = {item["name"]: item["state"] for item in llm["providers"]}
    assert states["groq"] == "no_key"

    assert "layer_counts" in llm and "last_result" in llm
    assert {"enabled", "model", "cooldown_seconds", "budget", "last_source"} <= set(
        llm["stt"]
    )

    curiosity = data["curiosity"]
    assert {"enabled", "items", "next_in_minutes", "last_question"} <= set(curiosity)


def test_stt_snapshot_does_not_register_budget(client):

    from cosmo.ai.llm.router import get_llm_router
    from cosmo.audio.stt.groq_stt import groq_stt

    before = set(get_llm_router().budget.snapshot())

    groq_stt.snapshot()
    client.get("/api/observability")

    assert set(get_llm_router().budget.snapshot()) == before


def test_compact_status_has_latency_and_recent_behaviors(client):

    data = client.get("/api/status/compact").json()

    assert set(data["latency"]["stages"]) == set(STAGES)
    assert isinstance(data["behavior"].get("recent_behaviors"), list)


def test_recent_behaviors_only_what_was_spoken():

    from types import SimpleNamespace

    from cosmo.cognition.behavior.behavior_engine import RECENT_LIMIT, BehaviorEngine

    engine = BehaviorEngine()
    ctx = SimpleNamespace(today="2026-12-07")

    def spoke(behavior_id, text, at):
        behavior = SimpleNamespace(
            id=behavior_id, trigger="tick", conditions={}, variants=None, effects={}
        )
        engine._record(behavior, ctx, text, at)

    for index, behavior_id in enumerate(("saudacao", "curiosidade", "musica")):
        spoke(behavior_id, f"fala {behavior_id}", 100.0 + index)

    # Nova tentativa sem fala (LLM fora) mexe em last_run, mas não na lista.
    engine.last_run["piada"] = 999.0

    recent = engine.recent_behaviors()

    assert [item["id"] for item in recent] == ["musica", "curiosidade", "saudacao"]
    assert recent[0] == {"id": "musica", "at": 102.0, "text": "fala musica"}

    for index in range(RECENT_LIMIT + 3):
        spoke(f"b{index}", "oi", 200.0 + index)

    assert len(engine.recent_behaviors()) == RECENT_LIMIT


def test_llm_latency_only_when_the_router_answered(monkeypatch):

    from types import SimpleNamespace

    from cosmo.cognition.conversation import conversation_pipeline as module

    tracker = LatencyTracker()
    monkeypatch.setattr(module, "latency_tracker", tracker)

    before = {"provider": "groq"}
    pipeline = module.ConversationPipeline(
        llm_provider=SimpleNamespace(last_result=before)
    )
    started = module.time.perf_counter() - 1.0
    speech = SimpleNamespace(first_chunk_at=started + 0.4)

    # Comando local: o roteador não respondeu, nada é medido.
    pipeline._record_latency(started, before, speech)
    assert tracker.snapshot()["stages"]["llm_total"]["count"] == 0

    pipeline.llm_provider.last_result = {"provider": "groq"}
    pipeline._record_latency(started, before, speech)

    stages = tracker.snapshot()["stages"]
    assert stages["llm_total"]["count"] == 1 and stages["llm_total"]["last_ms"] >= 1000
    assert stages["llm_first_token"]["last_ms"] == 400

    # Sem streaming (sem 1º trecho): só o total.
    pipeline.llm_provider.last_result = {"provider": "gemini"}
    pipeline._record_latency(started, before, None)
    stages = tracker.snapshot()["stages"]
    assert stages["llm_total"]["count"] == 2 and stages["llm_first_token"]["count"] == 1


def test_observability_has_no_secrets(client, monkeypatch):

    secret = "gsk_TESTE0SEGREDO0NAO0PODE0VAZAR"

    for name in (
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_ACCOUNT_ID",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.setenv(name, secret)

    for path in ("/api/observability", "/api/status/compact"):
        response = client.get(path)

        assert response.status_code == 200
        assert secret not in response.text, path
        assert "TESTE0SEGREDO" not in response.text, path

    providers = {
        item["name"]: item
        for item in client.get("/api/observability").json()["llm"]["providers"]
    }
    assert providers["groq"]["state"] != "no_key"


def test_observability_survives_broken_sources(client, monkeypatch):

    from cosmo.ai.llm import router
    from cosmo.cognition.curiosity.curiosity_manager import curiosity_manager
    from cosmo.core.runtime import latency

    def boom(*args, **kwargs):
        raise RuntimeError("falhou com gsk_SEGREDO0NO0ERRO")

    monkeypatch.setattr(router, "get_llm_router", boom)
    monkeypatch.setattr(curiosity_manager, "snapshot", boom)
    monkeypatch.setattr(latency.latency_tracker, "snapshot", boom)

    response = client.get("/api/observability")

    assert response.status_code == 200
    assert "gsk_SEGREDO0NO0ERRO" not in response.text

    data = response.json()
    assert "error" in data["llm"]
    assert "error" in data["curiosity"]
    assert "error" in data["latency"]
    assert client.get("/api/status/compact").status_code == 200


# ---------------------------------------------------------------------
# Páginas (pt-BR) e cards novos do painel
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "title"),
    [
        ("/", "Painel"),
        ("/vision", "Visão"),
        ("/logs", "Logs"),
        ("/events", "Eventos"),
        ("/memory", "Memória"),
        ("/pessoas", "Pessoas"),
        ("/conversations", "Conversas"),
        ("/status", "Status"),
    ],
)
def test_pages_render_in_portuguese(client, path, title):

    response = client.get(path)

    assert response.status_code == 200
    assert f"<h1>{title}</h1>" in response.text

    for english in ("Runtime overview", "Refresh", "Waiting...", "Loading..."):
        assert english not in response.text, (path, english)


def test_dashboard_has_the_new_cards(client):

    html = client.get("/").text

    for element_id in (
        "latency-tiles",
        "llm-providers",
        "llm-stt",
        "llm-layers",
        "curiosity-last",
        "curiosity-pending",
        "behavior-recent",
    ):
        assert f'id="{element_id}"' in html, element_id
