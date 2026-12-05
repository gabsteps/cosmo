from cosmo.core.fallback.fallback_messages import (
    FallbackMessages
)


# Resposta falada logo após a wake word, antes de começar a ouvir.
WAKEWORD_ACK = "sim?"

# Mensagem falada pelo tts_fallback em timeout do event bus.
TIMEOUT_MESSAGE = "Não entendi o que disse."


# Frases curtas e fixas pré-sintetizadas no warmup do TTS.
# Só entram mensagens que o fluxo realmente fala hoje.
# A fala usa o cache apenas quando o texto bate exatamente.
CACHED_PHRASES = (
    WAKEWORD_ACK,
    TIMEOUT_MESSAGE,
    FallbackMessages.STT_EMPTY,
    FallbackMessages.LLM_TIMEOUT,
    FallbackMessages.LLM_ERROR,
    FallbackMessages.COMMAND_INCOMPLETE,
)
