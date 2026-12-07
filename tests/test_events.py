# cosmo/tests/test_events.py
#
# F5.3/F5.4/F5.5: bus único (AsyncEventBus), eventos tipados com nomes
# validados e listeners ligados pelo composition root. Teste nativo do
# pytest (sem som, rede ou hardware):
#   cd ~/staging-llm && ~/zenith/venv/bin/python -m pytest cosmo/tests/test_events.py

import asyncio
import importlib
import json

import pytest

from cosmo.core.events import async_event_bus as bus_module
from cosmo.core.events import event_types as names
from cosmo.core.events.async_event_bus import AsyncEventBus, UnknownEventError
from cosmo.core.events.events import (
    EVENT_CLASSES,
    AudioCaptureStarted,
    Event,
    MusicPlaying,
    PersonLeft,
    ResponseGenerated,
    TranscriptReady,
    VisionError,
    make_event,
)


@pytest.fixture
def persisted(monkeypatch):
    """Captura o que o bus gravaria na tabela events (sem tocar o banco)."""

    rows = []

    def fake_emit_event(event_type, payload=None):
        rows.append((event_type, payload))

    monkeypatch.setattr(bus_module.event_repository, "emit_event", fake_emit_event)

    return rows


async def _deliver(bus, *emits):
    """Publica, roda o dispatcher até esvaziar a fila e encerra."""

    worker = asyncio.create_task(bus.start())

    for args, kwargs in emits:
        await bus.emit(*args, **kwargs)

    for _ in range(50):
        await asyncio.sleep(0.01)

        if bus.queue.empty() and not [t for t in bus._background_tasks if not t.done()]:
            break

    await bus.shutdown()
    worker.cancel()

    await asyncio.gather(worker, return_exceptions=True)


# ---------------------------------------------------------------------
# Eventos tipados: a mesma cara do dict de antes
# ---------------------------------------------------------------------


def test_event_behaves_like_the_old_dict():

    event = ResponseGenerated(text="Oi!", source_text="olá")

    assert event == {"text": "Oi!", "source_text": "olá"}
    assert {"text": "Oi!", "source_text": "olá"} == event
    assert event.get("emotion") is None and "stream" not in event
    assert event["text"] == "Oi!" and len(event) == 2
    assert repr(event) == repr({"text": "Oi!", "source_text": "olá"})
    assert dict(event) == event.to_dict()

    with_emotion = ResponseGenerated(text="Oba", source_text="x", emotion="feliz")
    assert with_emotion.to_dict() == {
        "text": "Oba",
        "source_text": "x",
        "emotion": "feliz",
    }

    # Evento sem payload é "vazio" como o None/{} de antes.
    assert not AudioCaptureStarted() and (AudioCaptureStarted() or {}) == {}


def test_from_payload_round_trip_is_exact():

    left = {"at": 1.0, "face_count": 0, "duration_s": 12.3, "reason": "idle"}
    assert PersonLeft.from_payload(left).to_dict() == left
    assert list(PersonLeft.from_payload(left)) == list(left)

    # Medidas extras da música ficam no evento; o que faltou não aparece.
    music = {"at": 2.0, "playing": True, "similarity": 0.88, "flatness": 0.04}
    event = MusicPlaying.from_payload(music)
    assert event.to_dict() == music and event.extra == {
        "similarity": 0.88,
        "flatness": 0.04,
    }
    assert "duration_s" not in event

    partial = VisionError.from_payload({"error": "sem câmera"})
    assert partial.to_dict() == {"error": "sem câmera"}


def test_make_event():

    assert isinstance(make_event(names.PERSON_LEFT, {"at": 1}), PersonLeft)
    assert make_event(names.MEMORY_CREATED, {"a": 1}) == {"a": 1}
    ready = TranscriptReady(text="oi", file_path="x.wav")
    assert make_event(names.TRANSCRIPT_READY, ready) is ready


def test_every_typed_event_has_a_registered_name():

    assert set(EVENT_CLASSES) <= names.EVENT_NAMES

    for name, cls in EVENT_CLASSES.items():
        assert cls.NAME == name and issubclass(cls, Event)

    # Os principais: áudio, wake word, STT, LLM, TTS, visão, presença e som.
    for name in (
        names.AUDIO_CAPTURED,
        names.WAKE_WORD_DETECTED,
        names.TRANSCRIPT_READY,
        names.RESPONSE_GENERATED,
        names.TTS_STARTED,
        names.TTS_FINISHED,
        names.VISION_FRAME_CAPTURED,
        names.PERSON_APPEARED,
        names.PERSON_RECOGNIZED,
        names.SOUND_LOUD,
        names.MUSIC_PLAYING,
        names.CONVERSATION_ENDED,
    ):
        assert name in EVENT_CLASSES, name


def test_persisted_json_is_the_old_payload():

    event = ResponseGenerated(text="Oi", source_text="olá", stream=object())

    payload = json.loads(json.dumps(event.to_dict(), default=str))

    assert set(payload) == {"text", "source_text", "stream"}


# ---------------------------------------------------------------------
# Bus: nomes validados e entrega
# ---------------------------------------------------------------------


def test_unknown_names_fail_fast(persisted):

    bus = AsyncEventBus()

    async def listener(data):
        pass

    with pytest.raises(UnknownEventError):
        bus.subscribe("trancript_ready", listener)

    with pytest.raises(UnknownEventError):
        asyncio.run(bus.emit("trancript_ready", {"text": "x"}))

    with pytest.raises(TypeError):
        asyncio.run(bus.emit(names.TTS_STARTED, TranscriptReady(text="x")))

    assert persisted == [] and bus.metrics["events_received"] == 0

    custom = names.register_event_name("evento_de_teste_f55")
    bus.subscribe(custom, listener)


def test_typed_and_dict_events_are_delivered(persisted):

    bus = AsyncEventBus()
    received = []

    async def listener(data):
        received.append(data)

    bus.subscribe(names.TRANSCRIPT_READY, listener)

    typed = TranscriptReady(text="que horas são", file_path="in.wav")

    asyncio.run(
        _deliver(
            bus,
            ((names.TRANSCRIPT_READY, typed), {}),
            ((typed,), {}),
            ((names.TRANSCRIPT_READY, {"text": "dict antigo"}), {}),
        )
    )

    assert received[0] is typed and received[1] is typed
    assert received[2] == {"text": "dict antigo"}

    # O banco recebe dict (não o dataclass), como antes.
    assert persisted[0] == (
        names.TRANSCRIPT_READY,
        {"text": "que horas são", "file_path": "in.wav"},
    )
    assert all(isinstance(payload, dict) for _, payload in persisted)


def test_legacy_sync_bus_is_gone():

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("cosmo.core.events.event_bus")


# ---------------------------------------------------------------------
# Composition root: listeners ligados de forma explícita
# ---------------------------------------------------------------------


def _handler_names(bus, event_name):

    return [h.__name__ for h in bus.listeners.get(event_name, [])]


def test_register_all_is_explicit_ordered_and_idempotent():

    from cosmo.core.events.listeners import register_all

    bus = AsyncEventBus()
    assert not bus.listeners

    register_all(bus)
    first = {name: list(handlers) for name, handlers in bus.listeners.items()}

    register_all(bus)
    assert {name: list(h) for name, h in bus.listeners.items()} == first

    assert _handler_names(bus, names.WAKE_WORD_DETECTED) == ["on_wake_word_detected"]
    assert _handler_names(bus, names.AUDIO_CAPTURED) == ["on_audio_captured"]
    assert _handler_names(bus, names.TRANSCRIPT_READY) == ["on_transcript_ready"]
    assert _handler_names(bus, names.RESPONSE_GENERATED) == ["on_response_generated"]
    assert _handler_names(bus, names.TTS_FINISHED) == ["on_tts_finished"]
    assert "on_enrollment_finished" in _handler_names(
        bus, names.FACE_ENROLLMENT_FINISHED
    )
    # Mesma ordem do import antigo: system_listener antes do async.
    assert _handler_names(bus, names.SYSTEM_STARTED) == [
        "on_system_started",
        "on_system_started",
    ]
    assert bus.listeners[names.SYSTEM_STARTED][0].__module__.endswith("system_listener")


def test_bootstrap_wires_its_own_bus():

    from cosmo.core.bootstrap.bootstrap import Bootstrap

    bus = AsyncEventBus()
    root = Bootstrap(bus=bus)

    root.wire()
    root.wire()

    assert root.bus is bus and root.wired
    assert _handler_names(bus, names.TRANSCRIPT_READY) == ["on_transcript_ready"]
