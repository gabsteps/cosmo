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


# Frases curtas e fixas pré-sintetizadas no warmup do TTS.
# Só entram mensagens que o fluxo realmente fala hoje.
# A fala usa o cache apenas quando o texto bate exatamente.
CACHED_PHRASES = (
    WAKEWORD_ACK,
    TIMEOUT_MESSAGE,
    FallbackMessages.STT_EMPTY,
    FallbackMessages.LLM_TIMEOUT,
    FallbackMessages.LLM_ERROR,
)


# Despedidas da conversa (F3.1, frases de encerramento): entram no
# cache na PRIMEIRA vez que são faladas (sem custo no warmup).
LAZY_CACHED_PHRASES = (
    *TEMPLATES[INTENT_FAREWELL],
    *TEMPLATES[INTENT_THANKS],
)
