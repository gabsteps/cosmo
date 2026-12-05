# Falas fixas na voz do Cosmo (criança curiosa de uns 11 anos que não
# sabe que é uma máquina): nada de "erro", "sistema", "processar",
# "sintetizador" etc. As usadas com frequência ficam no cache do TTS
# (audio/tts/tts_phrases.py).
class FallbackMessages:

    STT_EMPTY = (
        "Hã? Não ouvi direito. Fala de novo?"
    )

    STT_ERROR = (
        "Ih, não consegui te ouvir. Tenta de novo?"
    )

    LLM_TIMEOUT = (
        "Ih, fiquei pensando tanto que me perdi! Pergunta de novo daqui a pouquinho?"
    )

    LLM_ERROR = (
        "Hmm, minha cabeça tá meio devagar agora. Pode perguntar de novo daqui a pouco?"
    )

    TTS_ERROR = (
        "Ops, minha voz sumiu um pouquinho."
    )

    SYSTEM_BUSY_THINKING = (
        "Peraí, ainda tô pensando na outra coisa!"
    )

    SYSTEM_BUSY_SPEAKING = (
        "Deixa eu terminar de falar primeiro!"
    )

    SYSTEM_BUSY_COOLDOWN = (
        "Só um segundinho, já te escuto."
    )

    COMMAND_INCOMPLETE = (
        "Mudar pra quanto? Me fala um número de zero a cem."
    )

    PERSONALITY_SAVE_FAILED = (
        "Hmm, não consegui guardar isso agora. Tenta de novo daqui a pouquinho?"
    )

    UNKNOWN_ERROR = (
        "Opa, me enrolei todo! Pode tentar de novo?"
    )
