"""
Comandos de voz de personalidade ("aumenta o sarcasmo para 80").

Formato ESTRITO (frase normalizada: minúsculas, sem acentos/pontuação):

    [cortesias] VERBO [artigo/possessivo] [nível de] PARÂMETRO
        [(para|pra|em|a|até...) NÚMERO [por cento]] [cortesias]

- Verbo no início (depois de cortesias/vocativo), parâmetro logo em
  seguida, número só depois de uma preposição. Qualquer outra coisa
  vai para a conversa: "meu humor muda toda hora", "na escola a
  disciplina dele sobe dez vezes" e "bota humor nisso, conta 2 piadas"
  não são comandos (antes viravam ajustes permanentes por engano).
- Incompleto: verbo no início + parâmetro, sem número ("aumenta o
  humor", "reduza a honestidade para").

Aliases, números e verbos vêm do banco; as listas reserva abaixo
cobrem os 18 parâmetros e os números quando o banco não responde.
"""

import re
import unicodedata

from dataclasses import dataclass

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.data.database.repositories.personality_command_repository import (
    personality_command_repository
)


@dataclass(frozen=True)
class PersonalityCommand:

    spoken_param: str
    param: str
    value: int


@dataclass(frozen=True)
class PersonalityCommandParseResult:

    is_personality_command: bool
    is_complete: bool
    command: PersonalityCommand | None = None
    missing_value: bool = False
    spoken_param: str | None = None
    param: str | None = None


NOT_A_COMMAND = PersonalityCommandParseResult(
    is_personality_command=False,
    is_complete=False
)


class PersonalityCommandParser:

    FALLBACK_PARAMETER_ALIASES = {
        "verbosidade": "verbosity",
        "humor": "humor",
        "sarcasmo": "sarcasm",
        "honestidade": "honesty",
        "empatia": "empathy",
        "curiosidade": "curiosity",
        "confianca": "confidence",
        "formalidade": "formality",
        "adaptabilidade": "adaptability",
        "disciplina": "discipline",
        "imaginacao": "imagination",
        "estabilidade emocional": "emotional_stability",
        "pragmatismo": "pragmatism",
        "otimismo": "optimism",
        "engenhosidade": "resourcefulness",
        "alegria": "cheerfulness",
        "animacao": "cheerfulness",
        "engajamento": "engagement",
        "respeito": "respectfulness",
    }

    FALLBACK_NUMBER_WORDS = {
        "zero": 0,
        "um": 1,
        "uma": 1,
        "dois": 2,
        "duas": 2,
        "tres": 3,
        "quatro": 4,
        "cinco": 5,
        "seis": 6,
        "sete": 7,
        "oito": 8,
        "nove": 9,
        "dez": 10,
        "onze": 11,
        "doze": 12,
        "treze": 13,
        "quatorze": 14,
        "catorze": 14,
        "quinze": 15,
        "dezesseis": 16,
        "dezessete": 17,
        "dezoito": 18,
        "dezenove": 19,
        "vinte": 20,
        "trinta": 30,
        "quarenta": 40,
        "cinquenta": 50,
        "sessenta": 60,
        "setenta": 70,
        "oitenta": 80,
        "noventa": 90,
        "cem": 100,
        "cento": 100,
    }

    FALLBACK_COMMAND_WORDS = (
        "ajuste",
        "ajustar",
        "defina",
        "definir",
        "coloque",
        "colocar",
        "configure",
        "configurar",
        "mude",
        "mudar",
        "altere",
        "alterar",
        "reduza",
        "reduzir",
        "abaixe",
        "abaixar",
        "aumente",
        "aumentar",
        "suba",
        "subir",
    )

    # Imperativo informal falado ("aumenta o humor pra 80"). Sempre
    # somado às palavras do banco (que só tem "aumente", "reduza"...).
    INFORMAL_COMMAND_WORDS = (
        "aumenta",
        "diminui",
        "diminua",
        "diminuir",
        "reduz",
        "abaixa",
        "sobe",
        "coloca",
        "bota",
        "poe",
        "muda",
        "ajusta",
        "define",
    )

    # Palavras de comando do banco que não são verbos (não abrem frase).
    NON_VERB_COMMAND_WORDS = (
        "nivel",
        "parametro",
    )

    # Cortesias/vocativo aceitos antes do verbo ou no fim da frase.
    COURTESY_PREFIXES = (
        "voce pode",
        "por favor",
        "cosmo",
        "cosmos",
        "pode",
        "ei",
        "oi",
        "agora",
    )

    COURTESY_SUFFIXES = (
        "por favor",
        "cosmo",
        "agora",
        "ai",
        "ta",
        "ok",
    )

    # Entre o verbo e o parâmetro.
    # Até dois ("o seu humor").
    DETERMINERS = r"(?:(?:o|a|os|as|seu|sua|teu|tua|meu|minha)\s+){0,2}"
    LEVEL_WORDS = (
        r"(?:(?:nivel|grau|parametro|valor)\s+(?:de|do|da)\s+"
        r"(?:(?:seu|sua|teu|tua|meu|minha)\s+)?)?"
    )

    VALUE_PREPOSITIONS = r"(?:para|pra|pro|em|a|ate|no|na)"

    def parse(
        self,
        text: str
    ) -> PersonalityCommandParseResult:

        normalized = self._normalize(
            text
        )

        normalized = self._strip_courtesies(normalized)

        if not normalized:
            return NOT_A_COMMAND

        verbs = self._load_command_words()
        aliases = self._load_parameter_aliases()

        verb_pattern = "|".join(
            re.escape(word)
            for word in sorted(verbs, key=len, reverse=True)
        )

        alias_pattern = "|".join(
            re.escape(alias)
            for alias in sorted(aliases, key=len, reverse=True)
        )

        if not verb_pattern or not alias_pattern:
            return NOT_A_COMMAND

        head = re.match(
            rf"^(?:{verb_pattern})\s+{self.DETERMINERS}{self.LEVEL_WORDS}"
            rf"(?P<alias>{alias_pattern})\b\s*(?P<rest>.*)$",
            normalized
        )

        if not head:
            return NOT_A_COMMAND

        spoken_param = head.group("alias")
        param = aliases[spoken_param]
        rest = head.group("rest").strip()

        # Sem número: "aumenta o humor" ou "reduza a honestidade para".
        if not rest or re.fullmatch(self.VALUE_PREPOSITIONS, rest):
            return PersonalityCommandParseResult(
                is_personality_command=True,
                is_complete=False,
                missing_value=True,
                spoken_param=spoken_param,
                param=param
            )

        value_match = re.fullmatch(
            rf"{self.VALUE_PREPOSITIONS}\s+(?P<value>.+?)"
            r"(?:\s*(?:por\s*cento|porcento))?",
            rest
        )

        if not value_match:
            return NOT_A_COMMAND

        value = self._parse_value(
            value_match.group("value")
        )

        if value is None:
            return NOT_A_COMMAND

        return PersonalityCommandParseResult(
            is_personality_command=True,
            is_complete=True,
            command=PersonalityCommand(
                spoken_param=spoken_param,
                param=param,
                value=value
            )
        )

    # ---------------------------------------------------------
    # Vocabulário (banco + reserva)
    # ---------------------------------------------------------

    def _load_parameter_aliases(
        self
    ) -> dict[str, str]:

        try:
            rows = (
                personality_command_repository
                .get_active_parameter_aliases()
            )

            aliases = {}

            for row in rows:
                aliases[
                    self._normalize(row["alias"])
                ] = row["parameter"]

            if aliases:
                return aliases

        except Exception as error:
            logger.exception(
                f"Falha ao carregar aliases de personalidade: {error}"
            )

        return {
            self._normalize(alias): parameter
            for alias, parameter in self.FALLBACK_PARAMETER_ALIASES.items()
        }

    def _load_number_words(
        self
    ) -> dict[str, int]:

        # Números são números: o banco só acrescenta à lista reserva.
        number_words = {
            self._normalize(word): value
            for word, value in self.FALLBACK_NUMBER_WORDS.items()
        }

        try:
            rows = (
                personality_command_repository
                .get_active_number_words()
            )

            for row in rows:
                number_words[
                    self._normalize(row["word"])
                ] = int(row["value"])

        except Exception as error:
            logger.exception(
                f"Falha ao carregar números por extenso: {error}"
            )

        return number_words

    def _load_command_words(
        self
    ) -> tuple[str, ...]:

        words: tuple[str, ...] = ()

        try:
            rows = (
                personality_command_repository
                .get_active_command_words()
            )

            words = tuple(
                self._normalize(row["word"])
                for row in rows
            )

        except Exception as error:
            logger.exception(
                f"Falha ao carregar palavras de comando: {error}"
            )

        if not words:
            words = tuple(
                self._normalize(word)
                for word in self.FALLBACK_COMMAND_WORDS
            )

        return self._with_informal_words(
            tuple(
                word
                for word in words
                if word and word not in self.NON_VERB_COMMAND_WORDS
            )
        )

    def _with_informal_words(
        self,
        words: tuple[str, ...]
    ) -> tuple[str, ...]:

        extra = tuple(
            word
            for word in (
                self._normalize(item)
                for item in self.INFORMAL_COMMAND_WORDS
            )
            if word not in words
        )

        return words + extra

    # ---------------------------------------------------------
    # Texto
    # ---------------------------------------------------------

    def _strip_courtesies(
        self,
        text: str
    ) -> str:

        changed = True

        while changed and text:

            changed = False

            for word in sorted(self.COURTESY_PREFIXES, key=len, reverse=True):
                if text == word:
                    return ""
                if text.startswith(word + " "):
                    text = text[len(word) + 1:]
                    changed = True

            for word in sorted(self.COURTESY_SUFFIXES, key=len, reverse=True):
                if text.endswith(" " + word):
                    text = text[:-(len(word) + 1)]
                    changed = True

        return text.strip()

    def _normalize(
        self,
        text: str
    ) -> str:

        text = (text or "").lower().strip()

        text = unicodedata.normalize(
            "NFD",
            text
        )

        text = "".join(
            char
            for char in text
            if unicodedata.category(char) != "Mn"
        )

        # "80%" -> "80 por cento"; o resto da pontuação vira espaço.
        text = re.sub(r"(\d)\s*%", r"\1 por cento", text)
        text = re.sub(r"[^a-z0-9]+", " ", text)

        return re.sub(r"\s+", " ", text).strip()

    def _clamp(
        self,
        value: int
    ) -> int:

        return max(
            0,
            min(100, value)
        )

    def _parse_value(
        self,
        raw_value: str
    ) -> int | None:

        """
        "80", "oitenta", "oitenta e cinco", "cem". Só o número inteiro;
        qualquer palavra a mais invalida (não é comando).
        """

        raw_value = self._normalize(raw_value)

        if re.fullmatch(r"\d{1,3}", raw_value):
            return self._clamp(int(raw_value))

        number_words = self._load_number_words()

        parts = raw_value.split(" e ")

        if not 1 <= len(parts) <= 2:
            return None

        values = [number_words.get(part.strip()) for part in parts]

        if any(value is None for value in values):
            return None

        if len(values) == 2:
            tens, unit = values
            # "oitenta e cinco": dezena redonda + unidade.
            if not (20 <= tens <= 90 and tens % 10 == 0 and 1 <= unit <= 9):
                return None
            return self._clamp(tens + unit)

        return self._clamp(values[0])


personality_command_parser = PersonalityCommandParser()
