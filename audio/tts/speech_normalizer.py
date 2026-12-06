"""
Normalizador do texto falado: troca o que o Piper soletra por formas
faladas, antes de qualquer síntese (frase inteira, streaming, templates).

Conferido com o Piper (pt_BR-faber-medium, fonemas e áudio só em memória,
2026-12-06): "Hmm" saía "agá eme eme", "kkk" "cá cá cá", "rsrs" "erre esse
erre esse", "shh" "esse agá agá", "pss" letra a letra, "vc"/"blz" como
siglas. "Hã", "ahn", "aham", "uhum", "hein", "haha" já saem falados e
ficam como estão.
"""

import re


def _word(pattern: str) -> str:

    # Fronteira de palavra que aceita letras acentuadas.
    return rf"(?<![\w]){pattern}(?![\w])"


# (padrão, troca). Sem diferença de maiúsculas; a 1ª letra maiúscula do
# original é mantida ("Hmm, quem?" -> "Hum, quem?").
RULES = tuple(
    (re.compile(_word(pattern), re.IGNORECASE), replacement)
    for pattern, replacement in (
        (r"h+m+", "hum"),
        (r"k{3,}", "ká ká ká"),
        (r"(?:rs){2,}r?", ""),
        (r"s+h{2,}", "xiu"),
        (r"ps{2,}t?", "psiu"),
        (r"z{3,}", ""),
        (r"tsc+", ""),
        (r"vcs", "vocês"),
        (r"vc", "você"),
        (r"tbm|tb", "também"),
        (r"pq", "por que"),
        (r"blz", "beleza"),
        (r"msm", "mesmo"),
    )
)


def _replace(replacement: str):

    def apply(match: re.Match) -> str:

        if replacement and match.group(0)[0].isupper():
            return replacement[0].upper() + replacement[1:]

        return replacement

    return apply


# "27 °C", "27ºC" -> "27 graus" (o Piper lê o símbolo mal ou nem lê).
_DEGREES = re.compile(r"\s*[°º]\s*C(?![\w])")


def normalize_speech(text: str) -> str:

    if not text:
        return text

    result = _DEGREES.sub(" graus", text)

    for pattern, replacement in RULES:
        result = pattern.sub(_replace(replacement), result)

    if result == text:
        return text

    # O que foi removido não deixa espaço duplo, espaço antes da
    # pontuação nem pontuação solta no começo.
    result = re.sub(r"[ \t]{2,}", " ", result)
    result = re.sub(r"\s+([,.!?;:])", r"\1", result)
    result = re.sub(r"([,;:])(?=[,.!?;:])", "", result)
    result = re.sub(r"^[\s,.;:]+", "", result)

    return result.strip()
