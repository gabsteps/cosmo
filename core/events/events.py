"""
Eventos tipados (F5.5): um dataclass por evento, com o nome vindo de
event_types (módulo único de nomes).

Compatibilidade com o payload em dict (transição): todo evento também se
comporta como um Mapping só de leitura, com as mesmas chaves do dict que
ele substitui. Os listeners que fazem data.get("x"), data["x"],
"x" in data ou (data or {}) continuam funcionando, o repr é o do dict
(os logs não mudam) e o evento persistido no SQLite é o mesmo JSON.

- Campo opcional (metadata OMIT_NONE): fora do mapeamento quando None,
  como a chave que só entrava no dict em alguns casos (ex.: emotion).
- from_payload(dict): para quem ainda monta o dict (presença, som,
  reconhecimento). Chaves que faltam ficam fora do mapeamento e as não
  declaradas vão para extra: o dict volta idêntico em to_dict().
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from typing import Any, ClassVar

from cosmo.core.events import event_types as names


OMIT_NONE = {"omit_none": True}

# Campos internos (não são chaves do payload).
_INTERNAL = frozenset({"extra", "absent"})


def optional(default=None):
    """Campo que só aparece no payload quando não é None."""

    return field(default=default, metadata=OMIT_NONE)


@dataclass(kw_only=True, eq=False, repr=False)
class Event(Mapping):
    """Base: NAME (de event_types) e a visão de dict do payload."""

    NAME: ClassVar[str] = ""

    # Chaves do dict original que não são campos declarados.
    extra: dict = field(default_factory=dict, repr=False)

    # Campos declarados que não vieram no dict (from_payload).
    absent: frozenset = field(default_factory=frozenset, repr=False)

    # ---- construção a partir do dict antigo --------------------------

    @classmethod
    def from_payload(cls, payload: Mapping | None) -> Event:

        payload = dict(payload or {})

        declared = [f.name for f in fields(cls) if f.name not in _INTERNAL]

        values = {key: payload.pop(key) for key in declared if key in payload}

        absent = frozenset(key for key in declared if key not in values)

        return cls(**values, extra=payload, absent=absent)

    # ---- visão de dict -----------------------------------------------

    def to_dict(self) -> dict:

        data = {}

        for item in fields(self):
            if item.name in _INTERNAL or item.name in self.absent:
                continue

            value = getattr(self, item.name)

            if value is None and item.metadata.get("omit_none"):
                continue

            data[item.name] = value

        data.update(self.extra)

        return data

    def __getitem__(self, key):

        return self.to_dict()[key]

    def __iter__(self):

        return iter(self.to_dict())

    def __len__(self) -> int:

        return len(self.to_dict())

    def __eq__(self, other) -> bool:

        if isinstance(other, Event) and type(other) is not type(self):
            return False

        if isinstance(other, Mapping):
            return self.to_dict() == dict(other)

        return NotImplemented

    __hash__ = None

    def __repr__(self) -> str:

        # Igual ao dict de antes: os logs ("... {payload}") não mudam.
        return repr(self.to_dict())


# =========================
# SISTEMA
# =========================


@dataclass(kw_only=True, eq=False, repr=False)
class SystemStarted(Event):
    NAME: ClassVar[str] = names.SYSTEM_STARTED
    system: str = "Zenith Cosmo 42"


# =========================
# ÁUDIO E WAKE WORD
# =========================


@dataclass(kw_only=True, eq=False, repr=False)
class AudioCaptureStarted(Event):
    NAME: ClassVar[str] = names.AUDIO_CAPTURE_STARTED


@dataclass(kw_only=True, eq=False, repr=False)
class AudioCaptured(Event):
    NAME: ClassVar[str] = names.AUDIO_CAPTURED
    file_path: str


@dataclass(kw_only=True, eq=False, repr=False)
class WakeWordDetected(Event):
    NAME: ClassVar[str] = names.WAKE_WORD_DETECTED
    word: str


# =========================
# STT, LLM E TTS
# =========================


@dataclass(kw_only=True, eq=False, repr=False)
class TranscriptReady(Event):
    NAME: ClassVar[str] = names.TRANSCRIPT_READY
    text: str
    file_path: str | None = None


@dataclass(kw_only=True, eq=False, repr=False)
class ResponseGenerated(Event):
    """Resposta do LLM (ou fala pronta). Com stream, text é a 1ª frase."""

    NAME: ClassVar[str] = names.RESPONSE_GENERATED
    text: str
    source_text: str | None = None
    emotion: str | None = optional()
    stream: Any = optional()


@dataclass(kw_only=True, eq=False, repr=False)
class TtsStarted(Event):
    NAME: ClassVar[str] = names.TTS_STARTED
    text: str


@dataclass(kw_only=True, eq=False, repr=False)
class TtsFinished(Event):
    NAME: ClassVar[str] = names.TTS_FINISHED
    text: str


# =========================
# CONVERSA
# =========================


@dataclass(kw_only=True, eq=False, repr=False)
class ConversationEnded(Event):
    NAME: ClassVar[str] = names.CONVERSATION_ENDED
    session_id: str | None = None
    started_at: float | None = None
    ended_at: float | None = None
    duration_seconds: float | None = None
    turns: int = 0
    reason: str | None = None
    trigger: str | None = None
    windows: int = 0
    behavior: str | None = optional()


# =========================
# VISÃO
# =========================


@dataclass(kw_only=True, eq=False, repr=False)
class VisionStarted(Event):
    NAME: ClassVar[str] = names.VISION_STARTED
    camera_index: Any = None


@dataclass(kw_only=True, eq=False, repr=False)
class VisionStopped(Event):
    NAME: ClassVar[str] = names.VISION_STOPPED


@dataclass(kw_only=True, eq=False, repr=False)
class VisionError(Event):
    NAME: ClassVar[str] = names.VISION_ERROR
    error: str | None = None
    camera_state: str | None = optional()


@dataclass(kw_only=True, eq=False, repr=False)
class VisionFrameCaptured(Event):
    NAME: ClassVar[str] = names.VISION_FRAME_CAPTURED
    snapshot_path: str | None = None
    brightness: float | None = None
    image_quality: Any = None
    camera_state: str | None = None
    dark: bool = False


# =========================
# PRESENÇA E RECONHECIMENTO
# =========================


@dataclass(kw_only=True, eq=False, repr=False)
class PersonAppeared(Event):
    NAME: ClassVar[str] = names.PERSON_APPEARED
    at: float | None = None
    face_count: int = 0


@dataclass(kw_only=True, eq=False, repr=False)
class PersonLeft(Event):
    NAME: ClassVar[str] = names.PERSON_LEFT
    at: float | None = None
    face_count: int = 0
    duration_s: float | None = None
    reason: str | None = None


@dataclass(kw_only=True, eq=False, repr=False)
class MotionDetected(Event):
    NAME: ClassVar[str] = names.MOTION_DETECTED
    at: float | None = None
    face_count: int = 0


@dataclass(kw_only=True, eq=False, repr=False)
class PresenceUnknown(Event):
    NAME: ClassVar[str] = names.PRESENCE_UNKNOWN
    at: float | None = None
    face_count: int = 0
    previous: str | None = None


@dataclass(kw_only=True, eq=False, repr=False)
class PresenceRestored(Event):
    NAME: ClassVar[str] = names.PRESENCE_RESTORED
    at: float | None = None
    face_count: int = 0
    state: str | None = None
    unknown_s: float | None = None


@dataclass(kw_only=True, eq=False, repr=False)
class PersonRecognized(Event):
    NAME: ClassVar[str] = names.PERSON_RECOGNIZED
    at: float | None = None
    person_id: int | None = None
    name: str | None = None
    provisional: bool = False
    confidence: str | None = None
    similarity: float | None = None
    source: str | None = None


@dataclass(kw_only=True, eq=False, repr=False)
class FaceEnrollmentFinished(Event):
    NAME: ClassVar[str] = names.FACE_ENROLLMENT_FINISHED
    at: float | None = None
    status: str | None = None
    name: str | None = None
    person_id: int | None = None
    samples: int = 0
    known: bool = False


# =========================
# SOM DO AMBIENTE (F4.5)
# =========================


@dataclass(kw_only=True, eq=False, repr=False)
class SoundLoud(Event):
    NAME: ClassVar[str] = names.SOUND_LOUD
    at: float | None = None
    peak_rms: float | None = None
    noise_floor: float | None = None
    duration_s: float | None = None
    crest: float | None = None
    flatness: float | None = None


@dataclass(kw_only=True, eq=False, repr=False)
class MusicPlaying(Event):
    """playing True no início (com as medidas em extra), False no fim."""

    NAME: ClassVar[str] = names.MUSIC_PLAYING
    at: float | None = None
    playing: bool = True
    duration_s: float | None = optional()


@dataclass(kw_only=True, eq=False, repr=False)
class LongSilence(Event):
    NAME: ClassVar[str] = names.LONG_SILENCE
    at: float | None = None
    active: bool = True
    seconds: float | None = optional()


@dataclass(kw_only=True, eq=False, repr=False)
class PresenceHint(Event):
    NAME: ClassVar[str] = names.PRESENCE_HINT
    at: float | None = None
    kind: str | None = None


# =========================
# REGISTRO
# =========================

EVENT_CLASSES: dict[str, type[Event]] = {
    cls.NAME: cls
    for cls in (
        SystemStarted,
        AudioCaptureStarted,
        AudioCaptured,
        WakeWordDetected,
        TranscriptReady,
        ResponseGenerated,
        TtsStarted,
        TtsFinished,
        ConversationEnded,
        VisionStarted,
        VisionStopped,
        VisionError,
        VisionFrameCaptured,
        PersonAppeared,
        PersonLeft,
        MotionDetected,
        PresenceUnknown,
        PresenceRestored,
        PersonRecognized,
        FaceEnrollmentFinished,
        SoundLoud,
        MusicPlaying,
        LongSilence,
        PresenceHint,
    )
}


def make_event(name: str, payload: Mapping | None = None) -> Event | Mapping | None:
    """
    (nome, dict) -> evento tipado, para quem ainda monta o dict.
    Nome sem dataclass: devolve o payload como veio.
    """

    if isinstance(payload, Event):
        return payload

    cls = EVENT_CLASSES.get(name)

    if cls is None:
        return payload

    return cls.from_payload(payload)
