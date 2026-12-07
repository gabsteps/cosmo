"""
Frases de encerramento da conversa (F3.1): "valeu", "tchau",
"obrigado, só isso", "fica quieto", "agora não"...

Só frases CURTAS (até max_words palavras) e formadas inteiramente por
frases da lista + palavras soltas toleradas ("cosmo", "tá", "bom",
"ok"...). "obrigado pela explicação do vulcão, e a lava?" não encerra.
"""

import re
import unicodedata

from cosmo.core.config.settings_manager import config


KIND_FAREWELL = "farewell"
KIND_QUIET = "quiet"

# Usado quando a config não traz a seção (mesma lista do settings.yaml).
DEFAULT_END_PHRASES = {
    KIND_FAREWELL: (
        "tchau",
        "tchauzinho",
        "ate mais",
        "ate logo",
        "ate depois",
        "ate amanha",
        "valeu",
        "obrigado",
        "obrigada",
        "brigado",
        "brigada",
        "muito obrigado",
        "muito obrigada",
        "nao obrigado",
        "nao obrigada",
        "valeu pela ajuda",
        "obrigado pela ajuda",
        "obrigada pela ajuda",
        "obrigado so isso",
        "obrigada so isso",
        "valeu so isso",
        "era so isso",
        "por hoje e so",
    ),
    KIND_QUIET: (
        "fica quieto",
        "fica quieta",
        "fica quietinho",
        "fica quietinha",
        "fica em silencio",
        "silencio",
        "agora nao",
        "deixa pra la",
        "deixa para la",
        "deixa quieto",
        "esquece",
        "esquece isso",
        "pode parar",
        "para de falar",
        "chega",
        "cala a boca",
    ),
}

DEFAULT_MAX_WORDS = 5

# Wake words (wakeword.words) também são toleradas, como vocativo.
DEFAULT_WAKE_WORDS = ("cosmo", "cosmos", "cosme")

# Toleradas em qualquer posição de uma frase de encerramento: não
# mudam o sentido ("tá bom, valeu cosmo").
SOFT_WORDS = frozenset(
    {
        "ei",
        "oi",
        "ta",
        "bom",
        "ok",
        "okay",
        "beleza",
        "entao",
        "ah",
        "ai",
        "mesmo",
        "viu",
        "ne",
        "hein",
    }
)

# Expressões toleradas da mesma forma ("fica quieto, por favor").
SOFT_PHRASES = (
    ("por", "favor"),
    ("por", "gentileza"),
)

# Agradecimento: a despedida vira "de nada" em vez de "tchau".
THANKS_WORDS = frozenset(
    {
        "valeu",
        "obrigado",
        "obrigada",
        "brigado",
        "brigada",
    }
)


def normalize(text: str) -> str:

    text = unicodedata.normalize("NFD", (text or "").lower())

    text = "".join(char for char in text if unicodedata.category(char) != "Mn")

    return re.sub(r"[^a-z0-9]+", " ", text).strip()


class EndPhraseMatcher:
    def __init__(self, phrases: dict | None = None, max_words: int | None = None):

        settings = config.get("conversation", "end_phrases", default=None)

        if not isinstance(settings, dict):
            settings = {}

        if phrases is None:
            phrases = {
                kind: settings.get(kind) or DEFAULT_END_PHRASES[kind]
                for kind in (KIND_FAREWELL, KIND_QUIET)
            }

        if max_words is None:
            max_words = int(settings.get("max_words") or DEFAULT_MAX_WORDS)

        self.max_words = max_words

        self.wake_words = frozenset(
            normalize(word)
            for word in (
                config.get("wakeword", "words", default=None) or DEFAULT_WAKE_WORDS
            )
            if normalize(word)
        )

        self.soft_words = SOFT_WORDS | self.wake_words

        # (tokens, kind), as mais longas primeiro.
        self.phrases = sorted(
            (
                (tuple(normalize(phrase).split()), kind)
                for kind, items in phrases.items()
                for phrase in items or ()
                if normalize(phrase)
            ),
            key=lambda item: -len(item[0]),
        )

    def match(self, text: str) -> str | None:
        """KIND_FAREWELL, KIND_QUIET ou None."""

        tokens = normalize(text).split()

        meaningful = [token for token in tokens if token not in self.wake_words]

        if not meaningful or len(meaningful) > self.max_words:
            return None

        kinds = self._segment(tuple(tokens))

        if not kinds:
            return None

        # "valeu, pode parar": calar vence a despedida.
        if KIND_QUIET in kinds:
            return KIND_QUIET

        return KIND_FAREWELL

    def is_thanks(self, text: str) -> bool:

        return bool(THANKS_WORDS & set(normalize(text).split()))

    def _segment(self, tokens: tuple) -> set | None:
        """
        Tipos das frases que cobrem TODOS os tokens (com palavras
        toleradas entre elas), ou None. Precisa de ao menos uma frase.
        """

        memo = {}

        def solve(start: int):

            if start == len(tokens):
                return set()

            if start in memo:
                return memo[start]

            result = None

            for phrase, kind in self.phrases:
                end = start + len(phrase)

                if tokens[start:end] == phrase:
                    rest = solve(end)

                    if rest is not None:
                        result = rest | {kind}
                        break

            if result is None and tokens[start] in self.soft_words:
                result = solve(start + 1)

            if result is None:
                for soft in SOFT_PHRASES:
                    if tokens[start : start + len(soft)] == soft:
                        result = solve(start + len(soft))

                        if result is not None:
                            break

            memo[start] = result

            return result

        kinds = solve(0)

        return kinds or None


end_phrase_matcher = EndPhraseMatcher()
