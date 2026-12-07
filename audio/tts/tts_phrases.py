from cosmo.core.fallback.fallback_messages import (
    FallbackMessages
)

from cosmo.ai.llm.offline_responses import (
    INTENT_FAREWELL,
    INTENT_THANKS,
    TEMPLATES
)


# Resposta falada logo após a wake word, antes de começar a ouvir
# (decisão do Gabriel: "Oi?", mais natural para uma criança).
WAKEWORD_ACK = "Oi?"

# Mensagem falada pelo tts_fallback em timeout do event bus.
TIMEOUT_MESSAGE = "Ih, me perdi. Fala de novo?"


# Interjeição (F3.7): falada quando a 1ª frase da resposta demora
# (tts.interjection). Curtas, já na forma do normalizador da fala (o
# cache só serve o texto exato), sorteadas sem repetir a última.
# Só as bem curtas: a resposta espera o fim dela.
INTERJECTIONS = (
    "Hum...",
    "Deixa eu ver...",
    "Hum, peraí...",
)


# Interjeição da emoção (F3.11): às vezes, antes da 1ª frase da
# resposta, uma reação curta da emoção da tag ([feliz] -> "Oba!"). Voz
# do próprio Piper, sem efeito de áudio. Mesma regra: texto exato do
# cache, já na forma do normalizador.
EMOTION_INTERJECTIONS = {
    "feliz": ("Oba!", "Eba!", "Que legal!"),
    "surpreso": ("Uau!", "Eita!", "Nossa!"),
    "curioso": ("Hum...", "Opa!", "Ué..."),
    "triste": ("Ah...", "Poxa...", "Puxa vida..."),
    "bravo": ("Ei!", "Ah, não!", "Pô!"),
    "sem_graca": ("Hehe...", "Ih...", "Ops..."),
}


# Frases curtas e fixas pré-sintetizadas no warmup do TTS.
# Só entram mensagens que o fluxo realmente fala hoje.
# A fala usa o cache apenas quando o texto bate exatamente.
CACHED_PHRASES = (
    WAKEWORD_ACK,
    TIMEOUT_MESSAGE,
    FallbackMessages.STT_EMPTY,
    FallbackMessages.LLM_TIMEOUT,
    FallbackMessages.LLM_ERROR,
    *INTERJECTIONS,
    *dict.fromkeys(
        phrase
        for phrases in EMOTION_INTERJECTIONS.values()
        for phrase in phrases
        if phrase not in INTERJECTIONS
    ),
)


# Despedidas da conversa (F3.1, frases de encerramento): entram no
# cache na PRIMEIRA vez que são faladas (sem custo no warmup).
LAZY_CACHED_PHRASES = (
    *TEMPLATES[INTENT_FAREWELL],
    *TEMPLATES[INTENT_THANKS],
)
