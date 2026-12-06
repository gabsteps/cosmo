"""
Respostas-template da última camada (sem LLM nenhum).

Voz de uma criança curiosa de 10 a 13 anos. O personagem não sabe
que é uma máquina: nada de "erro", "conexão", "sistema" ou "processar".
"""

import random
import re
import unicodedata


INTENT_GREETING = "greeting"
INTENT_FAREWELL = "farewell"
INTENT_NOT_UNDERSTOOD = "not_understood"
INTENT_SLOW = "slow"
# Resposta a "valeu"/"obrigado" que encerra a conversa (F3.1).
INTENT_THANKS = "thanks"


TEMPLATES = {
    INTENT_GREETING: [
        "Oi! Que bom que você apareceu!",
        "Oiê! Tudo bem com você?",
        "Olá! Eu tava aqui pensando um monte de coisa. E aí, tudo bom?",
        "Oi, oi! Senti sua falta, sabia?",
        "E aí! Como foi o seu dia?",
    ],
    INTENT_FAREWELL: [
        "Tchau! Volta logo, tá?",
        "Até mais! Foi muito legal conversar com você.",
        "Tchauzinho! Depois você me conta as novidades.",
        "Até logo! Vou ficar aqui pensando no que a gente conversou.",
        "Falou! Até a próxima!",
    ],
    INTENT_THANKS: [
        "De nada! Qualquer coisa, me chama.",
        "Imagina! Tô por aqui, tá?",
        "De nada! Foi legal conversar com você.",
        "Que isso! Depois a gente conversa mais.",
    ],
    INTENT_NOT_UNDERSTOOD: [
        "Hã? Não entendi direito. Fala de novo?",
        "Opa, me perdi. Pode repetir?",
        "Hmm, acho que não peguei essa. Fala de outro jeito?",
        "Desculpa, me distraí! O que você disse?",
        "Não entendi nadinha. Repete pra mim?",
    ],
    INTENT_SLOW: [
        "Hmm, minha cabeça tá meio devagar agora. Pergunta de novo daqui a pouquinho?",
        "Ih, deu um branco total! Me dá um tempinho que já já eu lembro.",
        "Acho que a internet aqui tá ruim, não consegui descobrir isso agora. Tenta de novo daqui a pouco?",
        "Nossa, tô com a cabeça nas nuvens agora. Pode perguntar de novo mais tarde?",
        "Puxa, agora não tô conseguindo pensar direito nisso. Depois a gente volta nesse assunto, combinado?",
        "Ai, deu um nó no meu pensamento! Me pergunta de novo daqui a pouco?",
    ],
}


_GREETING_WORDS = (
    "oi",
    "oie",
    "oii",
    "ola",
    "bom dia",
    "boa tarde",
    "boa noite",
    "e ai",
    "tudo bem",
    "tudo bom",
    "eae",
)

_FAREWELL_WORDS = (
    "tchau",
    "ate logo",
    "ate mais",
    "ate amanha",
    "ate depois",
    "adeus",
    "vou dormir",
    "vou embora",
)

# Gírias curtas que só valem como despedida em frase curta
# ("fui no parque e falou..." não é despedida).
_FAREWELL_SHORT_WORDS = (
    "fui",
    "falou",
    "flw",
)


# Interjeições que, sozinhas, não dizem nada.
_FILLERS = {
    "ha", "han", "hein", "hum", "hmm", "humm", "ahn", "ah", "eh",
    "oh", "uh", "uhm", "ham", "ue", "ne", "ta", "e", "o", "a",
}


def _normalize(text: str) -> str:

    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^a-z0-9 ]+", " ", text.lower())

    return re.sub(r"\s+", " ", text).strip()


def _has_phrase(
    text: str,
    phrases
) -> bool:

    padded = f" {text} "

    return any(
        f" {phrase} " in padded
        for phrase in phrases
    )


def detect_intent(
    user_text: str,
    purpose: str = "chat"
) -> str:

    text = _normalize(user_text)

    # Sem nenhuma palavra de verdade: não entendeu.
    words = [
        word
        for word in text.split()
        if len(word) > 1 and word not in _FILLERS
    ]

    if not words:
        return INTENT_NOT_UNDERSTOOD

    if _has_phrase(text, _FAREWELL_WORDS):
        return INTENT_FAREWELL

    if len(text.split()) <= 4 and _has_phrase(text, _FAREWELL_SHORT_WORDS):
        return INTENT_FAREWELL

    # Saudação só quando a frase é curta (senão é uma pergunta).
    if len(words) <= 5 and _has_phrase(text, _GREETING_WORDS):
        return INTENT_GREETING

    return INTENT_SLOW


class OfflineResponder:

    def __init__(
        self,
        templates: dict | None = None,
        rng: random.Random | None = None
    ):

        self.templates = templates or TEMPLATES
        self.rng = rng or random.Random()
        self._last: dict[str, str] = {}

    def respond(
        self,
        user_text: str,
        purpose: str = "chat"
    ) -> tuple[str, str]:

        intent = detect_intent(user_text, purpose)

        return intent, self.pick(intent)

    def pick(
        self,
        intent: str
    ) -> str:

        """Uma frase sorteada do template, sem repetir a anterior."""

        options = self.templates.get(intent) or self.templates[INTENT_SLOW]

        # Evita repetir a mesma frase duas vezes seguidas.
        pool = [
            option
            for option in options
            if option != self._last.get(intent)
        ] or list(options)

        choice = self.rng.choice(pool)

        self._last[intent] = choice

        return choice


def last_user_text(
    messages: list[dict]
) -> str:

    for message in reversed(messages or []):

        if message.get("role") == "user":
            return str(message.get("content") or "")

    return ""
