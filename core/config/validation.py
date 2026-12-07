"""
Validação do settings.yaml no boot (F5.6).

Só confere, não converte: o Config continua entregando o dicionário lido
do YAML (nenhum comportamento muda). Chave ausente = o código usa o
padrão dele (por isso quase tudo é opcional).

- tipo ou intervalo inválido, ou chave obrigatória ausente: erro (o
  main.py não sobe e mostra a lista);
- chave desconhecida: só aviso (pode ser erro de digitação).

Ao criar uma chave nova no settings.yaml, declare-a aqui também.
"""

import sys
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)


# --------------------------------------------------------------------
# Tipos (strict: "5" não vale como 5 e "false" não vale como bool; um
# inteiro vale onde se espera float).
# --------------------------------------------------------------------

NonNeg = Annotated[float, Field(ge=0)]
Pos = Annotated[float, Field(gt=0)]
NonNegInt = Annotated[int, Field(ge=0)]
PosInt = Annotated[int, Field(ge=1)]
Prob = Annotated[float, Field(ge=0, le=1)]
Hour = Annotated[int, Field(ge=0, le=23)]
Percent = Annotated[float, Field(ge=0, le=100)]
Temperature = Annotated[float, Field(ge=0, le=2)]
Port = Annotated[int, Field(ge=1, le=65535)]
Byte = Annotated[int, Field(ge=0, le=255)]
Rgb = Annotated[list[Byte], Field(min_length=3, max_length=3)]
StrList = list[str]


def _check_timezone(value: str) -> str:

    try:
        ZoneInfo(value)
    except Exception:
        raise ValueError(f"fuso horário desconhecido: {value!r}")

    return value


TimeZone = Annotated[str, AfterValidator(_check_timezone)]


def _check_log_level(value: str) -> str:

    if value.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ValueError(f"nível de log desconhecido: {value!r}")

    return value


LogLevel = Annotated[str, AfterValidator(_check_log_level)]


class Section(BaseModel):
    # extra="allow": chave desconhecida não derruba, vira aviso
    # (unknown_keys).
    model_config = ConfigDict(
        extra="allow",
        strict=True,
    )


def _ascending(values, name):

    if values is not None and list(values) != sorted(values):
        raise ValueError(f"{name} deve estar em ordem crescente")


# --------------------------------------------------------------------
# Seções
# --------------------------------------------------------------------


class SystemCfg(Section):
    name: str | None = None
    codename: str | None = None
    language: str | None = None
    debug: bool | None = None
    shutdown_watchdog_seconds: Pos | None = None


class EvolutionCfg(Section):
    enabled: bool | None = None
    reflection_hour: Hour | None = None
    check_seconds: Pos | None = None
    max_daily_delta: NonNeg | None = None
    max_drift: NonNeg | None = None
    fallback_factor: Prob | None = None
    llm_purpose: str | None = None
    llm_timeout_seconds: Pos | None = None
    llm_max_tokens: PosInt | None = None
    max_exchanges: PosInt | None = None
    max_chars: PosInt | None = None
    weight_min: NonNeg | None = None
    weight_max: NonNeg | None = None
    weight_rate: NonNeg | None = None
    perception_min_change: NonNeg | None = None
    perception_days: PosInt | None = None
    perception_cooldown_days: NonNegInt | None = None


class PersonalityCfg(Section):
    enabled: bool | None = None
    active_profile: str | None = None
    profiles_path: str | None = None
    legacy_state: str | None = None
    evolution: EvolutionCfg | None = None

    @field_validator("legacy_state")
    @classmethod
    def _legacy(cls, value):
        if value is not None and value not in ("discard", "keep"):
            raise ValueError("use discard ou keep")
        return value


class BreakerCfg(Section):
    rate_limit_default_seconds: NonNeg | None = None
    rate_limit_max_seconds: NonNeg | None = None
    failure_base_seconds: NonNeg | None = None
    failure_max_seconds: NonNeg | None = None
    network_max_seconds: NonNeg | None = None
    payment_seconds: NonNeg | None = None


class BudgetCfg(Section):
    enabled: bool | None = None
    reserve_for_chat_percent: Percent | None = None
    protected_purposes: StrList | None = None
    retention_days: PosInt | None = None
    persist: bool | None = None


class LimitsCfg(Section):
    daily_requests: NonNegInt | None = None
    daily_tokens: NonNegInt | None = None


class ModelEntryCfg(Section):
    name: str
    daily_requests: NonNegInt | None = None
    daily_tokens: NonNegInt | None = None
    extra_body: dict[str, Any] | None = None
    timeout: Pos | None = None
    max_tokens: PosInt | None = None
    temperature: Temperature | None = None


class DiscoveryCfg(Section):
    enabled: bool | None = None
    url: str | None = None
    ttl_hours: Pos | None = None
    retry_minutes: Pos | None = None
    timeout: Pos | None = None
    max_models: PosInt | None = None
    free_only: bool | None = None
    min_expiration_days: NonNeg | None = None
    min_context: NonNegInt | None = None
    prefer: StrList | None = None
    exclude: StrList | None = None
    skip_configured_missing: bool | None = None


PROVIDER_TYPES = (
    "openai_compatible",
    "openai",
    "groq",
    "gemini",
    "openrouter",
    "ollama",
)


class ProviderCfg(Section):
    name: str
    type: str | None = None
    enabled: bool | None = None
    local: bool | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    requires_key: bool | None = None
    models: list[str | ModelEntryCfg] | None = None
    timeout: Pos | None = None
    connect_timeout: Pos | None = None
    reset_timezone: TimeZone | None = None
    rate_limit_scope: str | None = None
    failure_scope: str | None = None
    drop_history: bool | None = None
    max_models_per_request: PosInt | None = None
    extra_body: dict[str, Any] | None = None
    headers: dict[str, str] | None = None
    limits: LimitsCfg | None = None
    discovery: DiscoveryCfg | None = None
    quota_url: str | None = None
    quota_timeout: Pos | None = None
    provider_scope_markers: StrList | None = None
    daily_quota_markers: StrList | None = None
    # Ollama / camada local.
    keep_alive: str | int | None = None
    num_ctx: PosInt | None = None
    max_tokens: PosInt | None = None
    preload: bool | None = None
    compact_prompt: bool | None = None
    history_messages: NonNegInt | None = None
    temperature: Temperature | None = None
    models_after_timeout: bool | None = None
    system_prompt: str | None = None
    system_prompt_source: str | None = None
    system_prompt_sources: dict[str, Any] | None = None
    merge_system_messages: bool | None = None
    drop_system_prefixes: StrList | None = None

    @field_validator("type")
    @classmethod
    def _type(cls, value):
        if value is not None and value.lower() not in PROVIDER_TYPES:
            raise ValueError(
                f"tipo desconhecido {value!r} (use: {', '.join(PROVIDER_TYPES)})"
            )
        return value

    @field_validator("rate_limit_scope", "failure_scope")
    @classmethod
    def _scope(cls, value):
        if value is not None and value not in ("provider", "model"):
            raise ValueError("use provider ou model")
        return value


class LlmCfg(Section):
    temperature: Temperature | None = None
    max_tokens: PosInt | None = None
    streaming: bool | None = None
    total_timeout_seconds: Pos | None = None
    local_reserve_seconds: NonNeg | None = None
    min_attempt_seconds: NonNeg | None = None
    max_attempts_per_request: PosInt | None = None
    discovery_wait_seconds: NonNeg | None = None
    breaker: BreakerCfg | None = None
    budget: BudgetCfg | None = None
    providers: list[ProviderCfg] | None = None

    @model_validator(mode="after")
    def _unique_names(self):
        names = [p.name for p in self.providers or []]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise ValueError(f"providers com nome repetido: {dup}")
        return self


class AudioCfg(Section):
    sample_rate: PosInt
    channels: PosInt | None = None
    chunk_size: PosInt
    input_device_name: str | int | None = None
    warmup_discard_seconds: NonNeg | None = None
    warmup_max_extra_seconds: NonNeg | None = None
    warmup_dc_threshold: NonNeg | None = None
    highpass_hz: NonNeg | None = None
    highpass_order: PosInt | None = None
    filter_vosk_audio: bool | None = None
    capture_preroll_seconds: NonNeg | None = None
    capture_ignore_start_seconds: NonNeg | None = None
    no_speech_timeout_seconds: Pos | None = None
    silence_threshold: NonNeg | None = None
    silence_timeout: Pos | None = None
    end_of_speech: str | None = None
    vad_aggressiveness: Annotated[int, Field(ge=0, le=3)] | None = None
    vad_speech_ratio: Prob | None = None
    vad_min_rms: NonNeg | None = None
    vad_min_rms_ratio: NonNeg | None = None
    vad_max_quiet_seconds: Pos | None = None
    max_record_seconds: Pos | None = None
    noise_log_interval_seconds: NonNeg | None = None
    adaptive_threshold: bool | None = None
    adaptive_threshold_factor: Pos | None = None

    @field_validator("end_of_speech")
    @classmethod
    def _eos(cls, value):
        if value is not None and value not in ("vad", "rms"):
            raise ValueError("use vad ou rms")
        return value


class GroqSttCfg(Section):
    base_url: str | None = None
    api_key_env: str | None = None
    model: str | None = None
    language: str | None = None
    timeout_seconds: Pos | None = None
    timeout_per_audio_second: NonNeg | None = None
    daily_requests: NonNegInt | None = None
    daily_audio_seconds: NonNeg | None = None
    reset_timezone: TimeZone | None = None
    rate_limit_cooldown_seconds: NonNeg | None = None
    max_cooldown_seconds: NonNeg | None = None
    failure_cooldown_seconds: NonNeg | None = None
    failure_max_cooldown_seconds: NonNeg | None = None
    no_speech_prob: Prob | None = None
    min_avg_logprob: float | None = None
    prompt: str | None = None
    hallucinations: StrList | None = None
    hallucinations_exact: StrList | None = None


class SttCfg(Section):
    provider: str | None = None
    groq: GroqSttCfg | None = None

    @field_validator("provider")
    @classmethod
    def _provider(cls, value):
        if value is not None and value not in ("groq", "vosk"):
            raise ValueError("use groq ou vosk")
        return value


class WakewordCfg(Section):
    enabled: bool | None = None
    words: StrList | None = None
    energy_threshold: NonNeg | None = None
    idle_sleep: NonNeg | None = None
    silence_grace_chunks: NonNegInt | None = None
    detection_cooldown: NonNeg | None = None
    require_final_result: bool | None = None
    grammar: bool | None = None
    grammar_decoys: StrList | None = None
    min_confidence: Prob | None = None
    log_unheard_text: bool | None = None


class SoundCfg(Section):
    enabled: bool | None = None
    resume_after_seconds: NonNeg | None = None
    activity_min_rms: NonNeg | None = None
    activity_factor: NonNeg | None = None
    loud_min_rms: NonNeg | None = None
    loud_factor: NonNeg | None = None
    loud_max_seconds: NonNeg | None = None
    loud_min_crest: NonNeg | None = None
    loud_min_flatness: Prob | None = None
    loud_rearm_seconds: NonNeg | None = None
    loud_cooldown_seconds: NonNeg | None = None
    music_window_seconds: Pos | None = None
    music_active_ratio: Prob | None = None
    music_max_dips: Prob | None = None
    music_min_similarity: Prob | None = None
    music_max_flatness: Prob | None = None
    music_stop_seconds: NonNeg | None = None
    long_silence_seconds: NonNeg | None = None
    hint_voice_seconds: NonNeg | None = None
    hint_cooldown_seconds: NonNeg | None = None
    summary_interval_seconds: NonNeg | None = None
    floor_window_seconds: Pos | None = None
    floor_percentile: Percent | None = None


class InterjectionCfg(Section):
    enabled: bool | None = None
    delay_seconds: NonNeg | None = None


class EmotionInterjectionCfg(Section):
    enabled: bool | None = None
    probability: Prob | None = None


class TtsCfg(Section):
    engine: str | None = None
    language: str | None = None
    locale: str | None = None
    model: str | None = None
    model_path: str | None = None
    voice: str | None = None
    speed: NonNeg | None = None
    pitch: NonNeg | None = None
    volume: NonNeg | None = None
    post_tts_cooldown: NonNeg | None = None
    piper_inprocess: bool | None = None
    phrase_cache: bool | None = None
    synthesis_timeout: Pos | None = None
    playback_timeout: Pos | None = None
    interjection: InterjectionCfg | None = None
    emotion_interjection: EmotionInterjectionCfg | None = None

    @field_validator("engine")
    @classmethod
    def _engine(cls, value):
        if value is not None and value not in ("piper", "espeak"):
            raise ValueError("use piper ou espeak")
        return value


class WeatherCfg(Section):
    enabled: bool | None = None
    city: str | None = None
    lat: Annotated[float, Field(ge=-90, le=90)] | None = None
    lon: Annotated[float, Field(ge=-180, le=180)] | None = None
    refresh_minutes: Pos | None = None
    timeout_seconds: Pos | None = None


class WorldCfg(Section):
    weather: WeatherCfg | None = None


class VisionCfg(Section):
    enabled: bool | None = None
    auto_capture: bool | None = None
    continuous: bool | None = None
    capture_interval: Pos | None = None
    camera_index: NonNegInt | str | None = None
    width: PosInt | None = None
    height: PosInt | None = None
    grayscale: bool | None = None
    snapshot_path: str | None = None
    warmup_frames: NonNegInt | None = None
    camera_open_retries: NonNegInt | None = None
    camera_open_retry_delay: NonNeg | None = None
    frame_flush_reads: NonNegInt | None = None
    frame_flush_delay: NonNeg | None = None
    camera_buffer_size: NonNegInt | None = None
    stream_flush_grabs: NonNegInt | None = None
    stream_fps: Pos | None = None
    stream_width: PosInt | None = None
    stream_height: PosInt | None = None
    blur_threshold: NonNeg | None = None
    black_frame_limit: PosInt | None = None
    black_frame_reopen_cooldown: NonNeg | None = None
    black_frame_reopen_max_cooldown: NonNeg | None = None
    black_frame_relapse_seconds: NonNeg | None = None
    black_frame_ae_kick: bool | None = None
    snapshot_stale_seconds: NonNeg | None = None
    face_detection_enabled: bool | None = None
    face_detector_backend: str | None = None
    face_yunet_model: str | None = None
    face_yunet_score_threshold: Prob | None = None
    face_yunet_input_width: PosInt | None = None
    face_yunet_weak_threshold: Prob | None = None
    face_cascade_path: str | None = None
    face_eye_cascade_path: str | None = None
    face_fps_active: Pos | None = None
    face_fps_idle: Pos | None = None
    face_detect_scale: Pos | None = None
    face_checks: Any = None
    presence_strong_score: Prob | None = None
    presence_appear_hits: PosInt | None = None
    presence_appear_window: Pos | None = None
    presence_appear_strong: bool | None = None
    presence_appear_with_motion: bool | None = None
    presence_leave_after: Pos | None = None
    presence_fast_hold: NonNeg | None = None
    presence_max_without_face: NonNeg | None = None
    motion_pixel_threshold: NonNeg | None = None
    motion_min_ratio: Prob | None = None
    motion_max_ratio: Prob | None = None
    motion_keepalive_ratio: Prob | None = None
    motion_confirm: NonNegInt | None = None
    motion_event_cooldown: NonNeg | None = None
    stream_face_allow_blurred: bool | None = None
    stream_face_min_area_ratio: Prob | None = None
    stream_face_min_size: NonNeg | None = None
    stream_face_scale_factor: Pos | None = None
    face_required_quality: bool | None = None
    face_scale_factor: Pos | None = None
    face_min_neighbors: NonNegInt | None = None
    face_min_size: NonNeg | None = None
    face_min_area_ratio: Prob | None = None
    face_max_center_y_ratio: Prob | None = None
    face_min_aspect_ratio: Pos | None = None
    face_max_aspect_ratio: Pos | None = None
    face_max_results: PosInt | None = None
    face_eye_validation_enabled: bool | None = None
    face_required_eyes: NonNegInt | None = None
    face_eye_scale_factor: Pos | None = None
    face_eye_min_neighbors: NonNegInt | None = None
    face_eye_min_size: NonNeg | None = None
    face_eye_required_min_area_ratio: Prob | None = None
    face_preprocess_enabled: bool | None = None
    face_clahe_clip_limit: NonNeg | None = None
    face_clahe_tile_grid_size: PosInt | None = None

    @field_validator("face_detector_backend")
    @classmethod
    def _backend(cls, value):
        if value is not None and value not in ("yunet", "haar"):
            raise ValueError("use yunet ou haar")
        return value


class FacesCfg(Section):
    recognition_enabled: bool | None = None
    sface_model: str | None = None
    color: bool | None = None
    min_face_px: NonNeg | None = None
    recognize_fps: Pos | None = None
    threshold: Annotated[float, Field(ge=-1, le=1)] | None = None
    maybe_threshold: Annotated[float, Field(ge=-1, le=1)] | None = None
    confirm_frames: PosInt | None = None
    match: str | None = None
    min_sharpness: NonNeg | None = None
    min_detection_score: Prob | None = None
    provisional_enabled: bool | None = None
    provisional_min_samples: PosInt | None = None
    provisional_max_samples: PosInt | None = None
    max_provisional: NonNegInt | None = None
    sighting_gap_seconds: NonNeg | None = None
    enroll_samples: PosInt | None = None
    enroll_min_samples: PosInt | None = None
    enroll_timeout_seconds: Pos | None = None
    enroll_dedup_similarity: Annotated[float, Field(ge=-1, le=1)] | None = None
    announce_wait_seconds: NonNeg | None = None
    max_samples_per_person: PosInt | None = None
    seen_write_seconds: NonNeg | None = None
    ask_name_enabled: bool | None = None
    ask_min_sightings: NonNegInt | None = None
    ask_cooldown_hours: NonNeg | None = None
    ask_max: NonNegInt | None = None
    answer_ttl_seconds: NonNeg | None = None

    @field_validator("match")
    @classmethod
    def _match(cls, value):
        if value is not None and value not in ("max", "top3"):
            raise ValueError("use max ou top3")
        return value


class PeopleCfg(Section):
    intimacy_enabled: bool | None = None
    session_points: NonNeg | None = None
    turn_points: NonNeg | None = None
    max_turns: NonNegInt | None = None
    minute_points: NonNeg | None = None
    max_minutes: NonNeg | None = None
    memory_points: NonNeg | None = None
    learned_points: NonNeg | None = None
    daily_cap: NonNeg | None = None
    decay_after_days: NonNeg | None = None
    decay_per_day: NonNeg | None = None
    bands: (
        Annotated[
            list[Annotated[float, Field(ge=0, le=100)]],
            Field(min_length=3, max_length=3),
        ]
        | None
    ) = None
    seed_named_intimacy: Percent | None = None
    greet_cooldown_hours: NonNeg | None = None

    @model_validator(mode="after")
    def _bands(self):
        _ascending(self.bands, "people.bands")
        return self


class EndPhrasesCfg(Section):
    max_words: PosInt | None = None
    farewell: StrList | None = None
    quiet: StrList | None = None


class ConversationCfg(Section):
    follow_up_enabled: bool | None = None
    follow_up_seconds: Pos | None = None
    follow_up_ignore_start_seconds: NonNeg | None = None
    max_turns: PosInt | None = None
    max_session_seconds: Pos | None = None
    history_max_messages: NonNegInt | None = None
    history_max_age_seconds: NonNeg | None = None
    history_max_chars: PosInt | None = None
    end_phrases: EndPhrasesCfg | None = None


class DrivesCfg(Section):
    rates: dict[str, float] | None = None
    deltas: dict[str, dict[str, float]] | None = None


class BehaviorCfg(Section):
    enabled: bool | None = None
    catalog_path: str | None = None
    tick_seconds: Pos | None = None
    quiet_hours: Annotated[list[Hour], Field(min_length=2, max_length=2)] | None = None
    max_per_hour: NonNegInt | None = None
    min_gap_seconds: NonNeg | None = None
    idle_grace_seconds: NonNeg | None = None
    startup_grace_seconds: NonNeg | None = None
    event_ttl_seconds: NonNeg | None = None
    pause_minutes: NonNeg | None = None
    evening_start_hour: Hour | None = None
    llm_purpose: str | None = None
    llm_timeout_seconds: Pos | None = None
    llm_max_tokens: PosInt | None = None
    llm_retry_seconds: NonNeg | None = None
    save_interval_seconds: Pos | None = None
    sysinfo_interval_seconds: Pos | None = None
    sleepy_energy_below: Percent | None = None
    bored_boredom_above: Percent | None = None
    mood_resend_seconds: NonNeg | None = None
    dark_presence_ttl_seconds: NonNeg | None = None
    room_silence_boredom_per_minute: NonNeg | None = None
    drives: DrivesCfg | None = None


class FaceCfg(Section):
    enabled: bool | None = None
    fb_device: str | None = None
    color: Rgb | None = None
    mouth: bool | None = None
    fps_awake: Pos | None = None
    fps_drowsy: Pos | None = None
    fps_asleep: Pos | None = None
    drowsy_after_seconds: NonNeg | None = None
    sleep_after_seconds: NonNeg | None = None
    night_drowsy_after_seconds: NonNeg | None = None
    night_sleep_after_seconds: NonNeg | None = None
    night_start_hour: Hour | None = None
    night_end_hour: Hour | None = None
    drowsy_brightness: Prob | None = None
    asleep_brightness: Prob | None = None
    emotion_hold_seconds: NonNeg | None = None
    backlight_dim: bool | None = None
    asleep_backlight_percent: Percent | None = None
    restore_console: bool | None = None


class FaceRecognitionCfg(Section):
    # Legado: lida por nenhum módulo (o reconhecimento é a seção faces).
    confidence_threshold: NonNeg | None = None


class MemoryCfg(Section):
    retrieval_enabled: bool | None = None
    retrieval_limit: NonNegInt | None = None
    extraction_enabled: bool | None = None
    learned_enabled: bool | None = None
    learned_limit: NonNegInt | None = None


class CuriosityGenerateCfg(Section):
    enabled: bool | None = None
    hour: Hour | None = None
    max_new: NonNegInt | None = None
    max_active: NonNegInt | None = None
    llm_purpose: str | None = None
    llm_max_tokens: PosInt | None = None
    llm_timeout_seconds: Pos | None = None
    learned_limit: NonNegInt | None = None
    said_hours: NonNeg | None = None
    said_limit: NonNegInt | None = None
    check_seconds: Pos | None = None


class CuriosityCfg(Section):
    enabled: bool | None = None
    behavior_id: str | None = None
    catalog_path: str | None = None
    interval_minutes: (
        Annotated[list[NonNeg], Field(min_length=2, max_length=2)] | None
    ) = None
    decline_cooldown_minutes: NonNeg | None = None
    ignored_cooldown_minutes: NonNeg | None = None
    retry_days: dict[str, NonNeg] | None = None
    max_attempts: PosInt | None = None
    answer_window_seconds: Pos | None = None
    generate: CuriosityGenerateCfg | None = None

    @model_validator(mode="after")
    def _interval(self):
        _ascending(self.interval_minutes, "curiosity.interval_minutes")
        return self


class LogsCfg(Section):
    level: LogLevel | None = None
    path: str | None = None
    file_max_bytes: PosInt | None = None
    file_backup_count: NonNegInt | None = None
    sqlite_enabled: bool | None = None
    sqlite_level: LogLevel | None = None


class MaintenanceCfg(Section):
    enabled: bool | None = None
    initial_delay_minutes: NonNeg | None = None
    interval_hours: Pos | None = None
    logs_retention_days: NonNeg | None = None
    events_retention_days: NonNeg | None = None
    vacuum_min_deleted_rows: NonNegInt | None = None
    vacuum_retry_minutes: NonNeg | None = None
    vacuum_max_retries: NonNegInt | None = None


class WebuiCfg(Section):
    enabled: bool | None = None
    host: str | None = None
    port: Port | None = None


class Settings(Section):
    system: SystemCfg | None = None
    personality: PersonalityCfg | None = None
    llm: LlmCfg | None = None
    audio: AudioCfg
    stt: SttCfg | None = None
    wakeword: WakewordCfg | None = None
    sound: SoundCfg | None = None
    tts: TtsCfg | None = None
    world: WorldCfg | None = None
    vision: VisionCfg | None = None
    faces: FacesCfg | None = None
    people: PeopleCfg | None = None
    conversation: ConversationCfg | None = None
    behavior: BehaviorCfg | None = None
    face: FaceCfg | None = None
    face_recognition: FaceRecognitionCfg | None = None
    memory: MemoryCfg | None = None
    curiosity: CuriosityCfg | None = None
    logs: LogsCfg | None = None
    maintenance: MaintenanceCfg | None = None
    webui: WebuiCfg | None = None


# --------------------------------------------------------------------
# API
# --------------------------------------------------------------------


def _path(loc) -> str:

    out = ""

    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"

        # Membros de união (ex.: "str" | "ModelEntryCfg") e tipos
        # internos do pydantic ("constrained-int", "function-after[...]")
        # não são chaves do YAML.
        elif (
            part.endswith("Cfg")
            or part in ("str", "int", "float", "bool")
            or part.startswith(("constrained-", "function-"))
            or "[" in part
        ):
            continue

        else:
            out += f".{part}" if out else part

    return out or "(raiz)"


def _format_errors(error: ValidationError) -> list[str]:

    seen = set()
    lines = []

    for item in error.errors(include_url=False):
        key = _path(item["loc"])
        message = item["msg"].removeprefix("Value error, ")

        if item["type"] == "missing":
            text = f"{key}: chave obrigatória ausente"

        else:
            text = f"{key} = {item.get('input')!r}: {message}"

        # União (str | modelo) repete o mesmo campo: um por chave.
        if key in seen:
            continue

        seen.add(key)
        lines.append(text)

    return lines


def unknown_keys(model: BaseModel, prefix: str = "") -> list[str]:
    """Chaves do YAML que nenhuma seção declara (só aviso)."""

    found = []

    for key in model.__pydantic_extra__ or {}:
        found.append(f"{prefix}{key}")

    for name in type(model).model_fields:
        value = getattr(model, name)

        if isinstance(value, BaseModel):
            found += unknown_keys(value, f"{prefix}{name}.")

        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, BaseModel):
                    found += unknown_keys(item, f"{prefix}{name}[{index}].")

    return found


def validate_settings(data) -> tuple[list[str], list[str]]:
    """
    Confere o settings.yaml já carregado.

    Retorna (erros, avisos): erros = tipo/intervalo inválido ou chave
    obrigatória ausente; avisos = chaves desconhecidas.
    """

    if not isinstance(data, dict):
        return (["o settings.yaml precisa ser um mapeamento (chave: valor)"], [])

    try:
        settings = Settings.model_validate(data)

    except ValidationError as error:
        return (_format_errors(error), [])

    return (
        [],
        [
            f"chave desconhecida no settings.yaml: {key}"
            for key in unknown_keys(settings)
        ],
    )


# EX_CONFIG: o unit do systemd não reinicia com este código
# (RestartPreventExitStatus), já que reiniciar não conserta a config.
CONFIG_ERROR_EXIT_CODE = 78


def check_settings_or_exit(data) -> list[str]:
    """
    Boot: com erro, escreve a lista no stderr (vai para o journal) e
    sai com CONFIG_ERROR_EXIT_CODE. Sem erro, devolve os avisos para
    o main.py logar.
    """

    errors, warnings = validate_settings(data)

    if errors:
        sys.stderr.write(
            "Cosmo não iniciou: core/config/settings.yaml inválido:\n"
            + "".join(f"  - {line}\n" for line in errors)
        )
        sys.stderr.flush()

        raise SystemExit(CONFIG_ERROR_EXIT_CODE)

    return warnings
