# =========================
# AUDIO
# =========================

WAKE_WORD_DETECTED = "wake_word_detected"

VOICE_ACTIVITY_STARTED = "voice_activity_started"
VOICE_ACTIVITY_ENDED = "voice_activity_ended"

TTS_STARTED = "tts_started"
TTS_FINISHED = "tts_finished"

AUDIO_CAPTURE_STARTED = "audio_capture_started"

AUDIO_CAPTURED = "audio_captured"

# Percepção sonora (F4.5, audio/perception/sound_monitor.py), só com o
# runtime em idle. sound_loud: barulho súbito e curto (payload: at,
# peak_rms, noise_floor, duration_s, crest). music_playing: som contínuo
# e estável (playing True no início, False no fim). long_silence: sala
# em silêncio por sound.long_silence_seconds (active True/False).
# presence_hint: voz ou barulho com a câmera em "unknown" (kind: voz |
# barulho); só uma pista, não muda a presença.
SOUND_LOUD = "sound_loud"
MUSIC_PLAYING = "music_playing"
LONG_SILENCE = "long_silence"
PRESENCE_HINT = "presence_hint"

# =========================
# TRANSCRIPT
# =========================

TRANSCRIPT_READY = "transcript_ready"
RESPONSE_GENERATED = "response_generated"

# =========================
# VISION
# =========================

FACE_DETECTED = "face_detected"

FACE_UNKNOWN = "face_unknown"

USER_RECOGNIZED = "user_recognized"

USER_LOST = "user_lost"

TRACKING_STARTED = "tracking_started"
TRACKING_STOPPED = "tracking_stopped"

VISION_STARTED = "vision_started"
VISION_STOPPED = "vision_stopped"
VISION_FRAME_CAPTURED = "vision_frame_captured"
VISION_ERROR = "vision_error"

# Presença (F2.5/F2.6), derivada da câmera contínua com histerese. Só
# nas transições, nunca por frame. Payload: at (epoch), face_count e, no
# person_left, duration_s e reason (idle: 15 s sem rosto nem movimento;
# no_face: só movimento, sem rosto, por vision.presence_max_without_face).
# motion_detected: movimento fora de presença ativa, no máximo 1 a cada
# vision.motion_event_cooldown s.
PERSON_APPEARED = "person_appeared"
PERSON_LEFT = "person_left"
MOTION_DETECTED = "motion_detected"
# Escureceu (lente coberta/luz apagada): não dá para saber se tem alguém.
# Só na entrada do escuro. Payload: at, face_count (0), previous (estado
# antes: absent|present). Na volta da luz sai presence_restored;
# um person_appeared só sai com nova confirmação; nenhum person_left.
PRESENCE_UNKNOWN = "presence_unknown"
# Saiu do escuro/desconhecido (inclusive no boot, quando a câmera passa a
# ver): a presença recomeça de "absent". Payload: at, face_count (0),
# state ("absent"), unknown_s (quanto tempo ficou desconhecido, ou None).
PRESENCE_RESTORED = "presence_restored"
# Reconhecimento facial (F4.1): a pessoa na frente da câmera mudou (ou a
# certeza subiu de "acho" para "certo"). Payload: at, person_id, name,
# provisional (visitante N sem nome), confidence (certo|acho),
# similarity (cosseno do SFace) e source (reconhecimento | cadastro |
# novo_visitante | nome).
PERSON_RECOGNIZED = "person_recognized"
# Fim do cadastro de rosto por voz (F4.1). Payload: at, status (ok |
# incompleto | erro), name, person_id, samples e known (a pessoa já
# tinha nome antes). O Cosmo fala o resultado quando o runtime fica idle.
FACE_ENROLLMENT_FINISHED = "face_enrollment_finished"


# =========================
# MEMORY
# =========================

MEMORY_CREATED = "memory_created"

MEMORY_UPDATED = "memory_updated"

MEMORY_DELETED = "memory_deleted"


# =========================
# CONVERSATION
# =========================

COMMAND_RECEIVED = "command_received"

CONVERSATION_STARTED = "conversation_started"

CONVERSATION_FINISHED = "conversation_finished"

# Fim de uma sessão de conversa (F3.1): da wake word até a janela de
# continuação expirar sem fala, uma frase de encerramento ou um limite.
# Payload (só metadados; é persistido): session_id, started_at,
# ended_at, duration_seconds, turns, reason, trigger, windows. Os textos
# ficam em memória: conversation_session.add_ended_listener().
# Gatilho da futura personalidade evolutiva (F3.10).
CONVERSATION_ENDED = "conversation_ended"


# =========================
# SYSTEM
# =========================

SYSTEM_STARTED = "system_started"

SYSTEM_SHUTDOWN = "system_shutdown"

SYSTEM_SLEEP = "system_sleep"

SYSTEM_WAKE = "system_wake"

ERROR_OCCURRED = "error_occurred"


# =========================
# NETWORK
# =========================

NETWORK_CONNECTED = "network_connected"

NETWORK_DISCONNECTED = "network_disconnected"


# =========================
# MOTION
# =========================

MOTION_STARTED = "motion_started"

MOTION_STOPPED = "motion_stopped"

OBSTACLE_DETECTED = "obstacle_detected"


# =========================
# COGNITION
# =========================

THOUGHT_CREATED = "thought_created"

INTENT_DETECTED = "intent_detected"

PLANNER_TASK_CREATED = "planner_task_created"


# =========================
# REGISTRO DOS NOMES (F5.5)
# =========================
# Todo evento publicado ou assinado no AsyncEventBus precisa estar aqui
# (constante em MAIÚSCULAS). Nome desconhecido = erro na hora (ValueError),
# não um evento que ninguém escuta. Testes registram nomes próprios com
# register_event_name().

EVENT_NAMES = frozenset(
    value
    for key, value in dict(globals()).items()
    if key.isupper() and isinstance(value, str)
)

_extra_names: set[str] = set()


def register_event_name(name: str) -> str:
    """Nome fora deste módulo (testes, experimentos)."""

    _extra_names.add(name)

    return name


def is_known_event(name) -> bool:

    return isinstance(name, str) and (name in EVENT_NAMES or name in _extra_names)
