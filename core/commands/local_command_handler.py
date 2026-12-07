"""
Respostas dos comandos locais (sem LLM), na voz do Cosmo.

O status existe para o operador: traz os números úteis (temperatura,
uso, fontes de ideias, tropeços), mas "embrulhados" no jeito de
criança. Memórias e desligar/reiniciar também falam como ele, sem
revelar que é uma máquina.
"""

import re

from cosmo.core.logger.logger_manager import (
    logger
)

from cosmo.data.diagnostics.diagnostics_manager import (
    diagnostics_manager
)

from cosmo.cognition.memory.memory_manager import (
    memory_manager
)

from cosmo.core.runtime.system_control import (
    system_control
)

from cosmo.core.commands.clock_answers import (
    date_answer,
    time_answer,
    weekday_answer
)


# Temperatura (°C) -> como a "cabeça" está.
HEAD_TEMPERATURE_WORDS = (
    (55, "fresquinha"),
    (70, "morna"),
    (85, "quente"),
)

HEAD_TEMPERATURE_MAX_WORD = "pegando fogo"

LAST_ERROR_MAX_CHARS = 120

# "Preferência do usuário: ..." -> só o que a pessoa disse.
_MEMORY_LABEL = re.compile(
    r"^[^:]{0,40}\bdo usu[aá]rio:\s*",
    re.IGNORECASE
)


def _plural(count: int, singular: str, plural: str) -> str:

    return f"{count} {singular if count == 1 else plural}"


def format_duration(total_seconds) -> str:

    """3725 -> "1 hora e 2 minutos" (para ser falado)."""

    try:
        total_seconds = int(total_seconds or 0)

    except (TypeError, ValueError):
        total_seconds = 0

    days, rest = divmod(max(0, total_seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60

    parts = []

    if days:
        parts.append(_plural(days, "dia", "dias"))

    if hours:
        parts.append(_plural(hours, "hora", "horas"))

    if minutes and not days:
        parts.append(_plural(minutes, "minuto", "minutos"))

    if not parts:
        return "menos de um minuto"

    if len(parts) == 1:
        return parts[0]

    return f"{', '.join(parts[:-1])} e {parts[-1]}"


def _current_person_id() -> int | None:

    """Pessoa confirmada ("certo" + rosto visto há pouco) ou None."""

    try:

        from cosmo.vision.recognition.identity import face_identity

        return face_identity.confirmed_person_id()

    except Exception:
        return None


# "Esquece tudo sobre mim" sem saber quem é: não apaga nada.
FORGET_WHO = "Hum, quem é você mesmo? Chega mais perto pra eu te ver."


class LocalCommandHandler:

    def handle(
        self,
        command: str
    ) -> str | None:

        if command == "system_status":
            return self._system_status()

        if command == "memory_list":
            return self._memory_list()

        if command == "memory_clear":
            return self._memory_clear()

        if command == "system_shutdown":
            return self._system_shutdown()

        if command == "system_restart":
            return self._system_restart()

        if command == "behavior_pause":
            return self._behavior_pause()

        if command == "behavior_resume":
            return self._behavior_resume()

        # Perguntas factuais sem LLM (F1.8).
        if command == "time_now":
            return time_answer()

        if command == "date_today":
            return date_answer()

        if command == "weekday_today":
            return weekday_answer()

        return None

    # ---------------------------------------------------------
    # Status (para o operador, na voz do Cosmo)
    # ---------------------------------------------------------

    def _system_status(
        self
    ) -> str:

        snapshot = diagnostics_manager.compact_snapshot()

        return self.format_status(snapshot)

    def format_status(
        self,
        snapshot: dict
    ) -> str:

        system = snapshot.get("system") or {}

        listener_errors = int(snapshot.get("listener_errors") or 0)
        listener_timeouts = int(snapshot.get("listener_timeouts") or 0)
        events_failed = int(snapshot.get("events_failed") or 0)
        last_error = snapshot.get("last_error")

        stumbled = bool(
            listener_errors
            or listener_timeouts
            or events_failed
            or last_error
        )

        lines = [
            "Tô de pé, mas tropecei um pouco." if stumbled else "Tô bem!",
            "Acordei faz "
            f"{format_duration(snapshot.get('uptime_seconds'))}.",
        ]

        temperature = system.get("temperature_celsius")

        if temperature is not None:
            lines.append(
                f"Minha cabeça tá {self._head_word(temperature)}, "
                f"uns {round(float(temperature))} graus."
            )

        cpu = system.get("cpu_percent")
        memory = system.get("memory_percent")

        if cpu is not None and memory is not None:
            lines.append(
                f"Tô pensando com força {round(float(cpu))} de 100, e "
                f"minha memória tá {round(float(memory))} por cento cheia."
            )

        disk = system.get("disk_percent")

        if disk is not None and float(disk) >= 85:
            lines.append(
                "Meu cantinho de guardar coisas tá quase lotado, "
                f"{round(float(disk))} por cento."
            )

        ideas = self._ideas_line(snapshot.get("llm") or {})

        if ideas:
            lines.append(ideas)

        queue_size = int(snapshot.get("queue_size") or 0)

        if queue_size:
            lines.append(
                f"Tenho {_plural(queue_size, 'coisa', 'coisas')} "
                "na fila pra fazer."
            )

        if stumbled:
            lines.append(
                f"Tropeços: {_plural(listener_errors, 'erro', 'erros')}, "
                f"{_plural(listener_timeouts, 'demora', 'demoras')} e "
                f"{_plural(events_failed, 'tarefa que falhou', 'tarefas que falharam')}."
            )

            if last_error:
                text = str(last_error).strip()

                if len(text) > LAST_ERROR_MAX_CHARS:
                    text = text[:LAST_ERROR_MAX_CHARS].rstrip() + "..."

                lines.append(f"O último foi: {text}.")

        else:
            lines.append("Nenhum tropeço até agora.")

        return " ".join(lines)

    def _head_word(
        self,
        temperature
    ) -> str:

        value = float(temperature)

        for limit, word in HEAD_TEMPERATURE_WORDS:
            if value < limit:
                return word

        return HEAD_TEMPERATURE_MAX_WORD

    def _ideas_line(
        self,
        llm: dict
    ) -> str:

        """Providers de LLM como "fontes de ideias" (ok / de folga)."""

        providers = llm.get("providers")

        if not isinstance(providers, dict) or not providers:
            return ""

        # Desligados no settings não contam.
        active = {
            name: state
            for name, state in providers.items()
            if state != "disabled"
        }

        if not active:
            return "Tô sem nenhuma fonte de ideias agora."

        working = [name for name, state in active.items() if state == "ok"]
        resting = [name for name, state in active.items() if state != "ok"]

        line = (
            f"Das minhas {len(active)} fontes de ideias, "
            f"{len(working)} {'tá' if len(working) == 1 else 'tão'} funcionando"
        )

        if resting:
            names = (
                resting[0]
                if len(resting) == 1
                else f"{', '.join(resting[:-1])} e {resting[-1]}"
            )
            verb = "tá" if len(resting) == 1 else "tão"
            line += f"; {names} {verb} de folga"

        return f"{line}."

    # ---------------------------------------------------------
    # Memórias
    # ---------------------------------------------------------

    def _memory_list(
        self
    ) -> str:

        # As de quem está na frente (F4 R2); sem ninguém, as globais.
        memories = memory_manager.get_recent_memories(
            limit=10,
            person_id=_current_person_id()
        )

        if not memories:
            return (
                "Hum, ainda não sei quase nada de você! "
                "Me conta alguma coisa?"
            )

        contents = [
            text
            for text in (
                _MEMORY_LABEL.sub(
                    "",
                    str(memory["content"] or "").strip()
                ).rstrip(".")
                for memory in memories
            )
            if text
        ]

        if not contents:
            return (
                "Hum, ainda não sei quase nada de você! "
                "Me conta alguma coisa?"
            )

        return (
            "Olha o que você já me contou: "
            f"{'. '.join(contents)}."
        )

    def _memory_clear(
        self
    ) -> str:

        # Só as de quem está na frente, confirmado pelo rosto; nunca as
        # globais nem as de outra pessoa.
        person_id = _current_person_id()

        if person_id is None:
            return FORGET_WHO

        count = memory_manager.clear_all_memories(
            person_id
        )

        if count == 0:
            return (
                "Não tinha nada pra esquecer. "
                "Eu ainda nem sabia nada de você!"
            )

        return (
            f"Pronto, esqueci {_plural(count, 'coisa', 'coisas')} sobre você. "
            "Que estranho... parece que a gente acabou de se conhecer."
        )

    # ---------------------------------------------------------
    # Proatividade (F2.4)
    # ---------------------------------------------------------

    def _behavior_pause(
        self
    ) -> str:

        from cosmo.cognition.behavior.behavior_engine import (
            behavior_engine
        )

        behavior_engine.pause()

        # A curiosidade também esfria (F3.9).
        try:

            from cosmo.cognition.curiosity.curiosity_manager import (
                curiosity_manager
            )

            curiosity_manager.snooze("pause")

        except Exception as error:

            logger.warning(f"Falha ao pausar a curiosidade: {error}")

        return "Tá bom, fico quietinho."

    def _behavior_resume(
        self
    ) -> str | None:

        from cosmo.cognition.behavior.behavior_engine import (
            behavior_engine
        )

        # Não estava pausado: "pode falar" é conversa (vai ao LLM).
        if not behavior_engine.resume():
            return None

        return "Oba! Então eu volto a puxar assunto."

    # ---------------------------------------------------------
    # Desligar / reiniciar
    # ---------------------------------------------------------

    def _system_shutdown(
        self
    ) -> str:

        system_control.request_shutdown()

        return (
            "Tá bom, vou tirar um cochilo. Até mais!"
        )

    def _system_restart(
        self
    ) -> str:

        system_control.request_restart()

        return (
            "Vou dar uma piscada bem comprida e já volto, tá?"
        )


local_command_handler = LocalCommandHandler()
