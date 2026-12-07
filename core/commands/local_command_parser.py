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
            # Proatividade (F2.4): "fica quieto" pausa as falas
            # espontâneas; "pode falar" retoma (só se estava pausado;
            # senão segue para o LLM como conversa).
            "fica quieto": "behavior_pause",
            "fica quieta": "behavior_pause",
            "fica quietinho": "behavior_pause",
            "fica quietinha": "behavior_pause",
            "fica em silencio": "behavior_pause",
            "fica quieto um pouco": "behavior_pause",
            "fica quietinho um pouco": "behavior_pause",
            "silencio": "behavior_pause",
            "para de falar": "behavior_pause",
            "pare de falar": "behavior_pause",
            "cala a boca": "behavior_pause",
            "nao fala nada": "behavior_pause",
            "pode falar": "behavior_resume",
            "pode voltar a falar": "behavior_resume",
            "volta a falar": "behavior_resume",
            "ja pode falar": "behavior_resume",
            "pode falar de novo": "behavior_resume",
        }

        # Perguntas factuais respondidas sem LLM (F1.8). Toda frase tem
        # "hoje", "agora" ou "são": "que dia é?" ou "horas" soltos podem
        # ser outra coisa ("que dia é o natal") e vão para o LLM.
        self.info_commands = {
            "que horas sao": "time_now",
            "que horas que sao": "time_now",
            "quantas horas sao": "time_now",
            "que hora e agora": "time_now",
            "que hora que e agora": "time_now",
            "que horas sao agora": "time_now",
            "que dia e hoje": "date_today",
            "que dia que e hoje": "date_today",
            "hoje e que dia": "date_today",
            "qual e data de hoje": "date_today",
            "qual data de hoje": "date_today",
            "que data e hoje": "date_today",
            "que dia da semana e hoje": "weekday_today",
            "hoje e que dia da semana": "weekday_today",
            "qual e dia da semana hoje": "weekday_today",
            "qual dia da semana e hoje": "weekday_today",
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

    # Cortesias a mais, só para as perguntas factuais ("me diz que
    # horas são"). Não valem para desligar/apagar ("sabe desligar").
    INFO_COURTESY_WORDS = (
        "voce sabe me dizer",
        "voce pode me dizer",
        "pode me dizer",
        "sabe me dizer",
        "voce sabe",
        "me diz ai",
        "me diz",
        "me diga",
        "me fala",
        "diz ai",
        "sabe",
        "hein",
    )

    # Artigos soltos não mudam o comando ("desligar o sistema" =
    # "desligar sistema"); saem dos dois lados da comparação.
    ARTICLES = {"o", "a", "os", "as"}

    # Desligar/reiniciar exigem frase deliberada (ver _is_deliberate).
    CRITICAL_INTENTS = {"system_shutdown", "system_restart"}

    # Únicas palavras aceitas DEPOIS do verbo quando a frase usa "pode".
    POLITE_TAIL = ("por gentileza", "por favor", "agora", "ja", "mesmo")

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
        ) or self._parse_from_fallback(
            candidates
        ) or self._parse_info(
            text
        )

        if (
            command in self.CRITICAL_INTENTS
            and not self._is_deliberate(text)
        ):

            logger.info(
                f"Comando {command} ignorado: frase com cara de "
                f"pergunta ou dirigida a outra pessoa"
            )

            return None

        return command

    def _is_deliberate(
        self,
        text: str
    ) -> bool:

        """
        Desligar/reiniciar só com pedido inequívoco ao Cosmo:

        - pergunta explícita ("?", em texto digitado) não vale. O Vosk
          não pontua, então na voz a regra que pesa é a seguinte;
        - com "pode" (cortesia que também forma pergunta), a frase tem
          que TERMINAR no verbo, com no máximo "por favor"/"agora"/"já"
          depois: "cosmo, pode desligar" vale; "pode desligar o
          cosmo?" (pedido a outra pessoa) e "pode desligar o sistema"
          não. Sem "pode", vale como antes ("desligar o cosmo").
        """

        if "?" in (text or ""):
            return False

        words = self._normalize(text).split()

        if "pode" not in words:
            return True

        rest = " ".join(
            words[words.index("pode") + 1:]
        )

        stripped = True

        while stripped:

            stripped = False

            for tail in self.POLITE_TAIL:

                if rest.endswith(" " + tail):

                    rest = rest[:-(len(tail) + 1)]

                    stripped = True

        return len(rest.split()) == 1

    def _parse_info(
        self,
        text: str
    ) -> str | None:

        """Hora/data (F1.8): frase inteira, com mais cortesias nas pontas."""

        candidates = self._candidates(
            self._normalize(text),
            extra=self.INFO_COURTESY_WORDS
        )

        for phrase, intent in self.info_commands.items():

            if phrase in candidates:
                return intent

        return None

    def _candidates(
        self,
        normalized: str,
        extra: tuple = ()
    ) -> set[str]:

        """A frase e as versões sem cortesias nas pontas."""

        courtesy = sorted(
            (*self.COURTESY_WORDS, *extra),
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
