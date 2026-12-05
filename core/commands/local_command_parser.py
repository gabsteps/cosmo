import re
import unicodedata

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.data.database.repositories.local_command_repository import (
    local_command_repository
)


class LocalCommandParser:

    def __init__(self):

        self.fallback_commands = {
            "diagnostico": "system_status",
            "diagnóstico": "system_status",
            "status": "system_status",
            "estado": "system_status",
            "relatorio": "system_status",
            "relatório": "system_status",
            "o que voce lembra sobre mim": "memory_list",
            "o que você lembra sobre mim": "memory_list",
            "listar memorias": "memory_list",
            "listar memórias": "memory_list",
            "limpar memorias": "memory_clear",
            "limpar memórias": "memory_clear",
            "esqueca tudo sobre mim": "memory_clear",
            "esqueça tudo sobre mim": "memory_clear",
        }

    # Palavras de cortesia/vocativo aceitas SÓ no início ou no fim
    # ("cosmo, desligar sistema por favor"). Já normalizadas.
    COURTESY_WORDS = (
        "por gentileza",
        "por favor",
        "obrigado",
        "obrigada",
        "favor",
        "pode",
        "mesmo",
        "cosmo",
        "cosmos",
        "cosme",
        "agora",
        "ai",
        "ei",
        "oi",
        "ok",
    )

    # Artigos soltos não mudam o comando ("desligar o sistema" =
    # "desligar sistema"); saem dos dois lados da comparação.
    ARTICLES = {"o", "a", "os", "as"}

    def parse(
        self,
        text: str
    ) -> str | None:

        """
        Casa a frase INTEIRA (normalizada), sem substring: "você sabe
        desligar a luz?" não desliga o Cosmo. Só cortesias no começo ou
        no fim são toleradas.
        """

        candidates = self._candidates(
            self._normalize(text)
        )

        if not candidates:
            return None

        command = self._parse_from_database(
            candidates
        )

        if command:
            return command

        return self._parse_from_fallback(
            candidates
        )

    def _candidates(
        self,
        normalized: str
    ) -> set[str]:

        """A frase e as versões sem cortesias nas pontas."""

        courtesy = sorted(
            self.COURTESY_WORDS,
            key=len,
            reverse=True
        )

        found = set()
        pending = [normalized]

        while pending:

            text = pending.pop()

            if not text or text in found:
                continue

            found.add(text)

            for word in courtesy:

                if text.startswith(word + " "):
                    pending.append(text[len(word) + 1:])

                if text.endswith(" " + word):
                    pending.append(text[:-(len(word) + 1)])

        return found | {
            self._without_articles(text)
            for text in found
        }

    def _without_articles(
        self,
        text: str
    ) -> str:

        return " ".join(
            word
            for word in text.split()
            if word not in self.ARTICLES
        )

    def _parse_from_database(
        self,
        candidates: set[str]
    ) -> str | None:

        try:
            commands = (
                local_command_repository
                .get_active_commands()
            )

            for command in commands:

                phrase = self._normalize(
                    command["phrase"]
                )

                if (
                    phrase in candidates
                    or self._without_articles(phrase) in candidates
                ):
                    return command["intent"]

            return None

        except Exception as error:

            logger.exception(
                f"Falha ao consultar comandos locais no banco: {error}"
            )

            return None

    def _parse_from_fallback(
        self,
        candidates: set[str]
    ) -> str | None:

        for phrase, intent in self.fallback_commands.items():

            normalized = self._normalize(phrase)

            if (
                normalized in candidates
                or self._without_articles(normalized) in candidates
            ):
                return intent

        return None

    def _normalize(
        self,
        text: str
    ) -> str:

        text = text.lower().strip()

        text = unicodedata.normalize(
            "NFD",
            text
        )

        text = "".join(
            char
            for char in text
            if unicodedata.category(char) != "Mn"
        )

        # Pontuação vira espaço; espaços colapsados.
        text = re.sub(r"[^a-z0-9]+", " ", text)

        return text.strip()


local_command_parser = LocalCommandParser()