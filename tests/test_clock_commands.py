"""
F1.8: hora e data como comando local (sem LLM).

    python -m cosmo.tests.test_clock_commands
"""

import asyncio
import random
from datetime import datetime

from cosmo.core.commands.clock_answers import (
    clock_phrase,
    date_answer,
    time_answer,
    weekday_answer,
)

from cosmo.core.commands.local_command_parser import local_command_parser

from cosmo.core.commands.local_command_handler import local_command_handler


def check(condition, message):

    if not condition:
        raise AssertionError(message)

    print(f"  ok: {message}")


def test_parser():

    print("\n[TEST] frases de hora/data casam a frase inteira")

    should_match = {
        "que horas são": "time_now",
        "Que horas são?": "time_now",
        "cosmo, que horas são": "time_now",
        "me diz que horas são por favor": "time_now",
        "você sabe que horas são": "time_now",
        "que horas são agora": "time_now",
        "quantas horas são": "time_now",
        "que hora é agora": "time_now",
        "que dia é hoje": "date_today",
        "que dia é hoje cosmo": "date_today",
        "qual é a data de hoje": "date_today",
        "me fala que dia é hoje": "date_today",
        "que dia da semana é hoje?": "weekday_today",
        "cosmo, hoje é que dia da semana": "weekday_today",
    }

    for text, intent in should_match.items():
        check(local_command_parser.parse(text) == intent, f"{text!r} -> {intent}")

    should_not_match = (
        "que dia é?",
        "quantas horas?",
        "horas",
        "que hora é",
        "qual é a data",
        "dia de hoje",
        "dia da semana",
        "que dia da semana é",
        "que horas são lá no japão",
        "que horas começa o jogo",
        "que dia é o natal",
        "que dia é o aniversário da vovó",
        "sabe desligar",
        "me diz desligar",
        "você sabe o que é um buraco negro",
    )

    for text in should_not_match:
        check(
            local_command_parser.parse(text) in (None, "memory_list"),
            f"{text!r} vai para o LLM",
        )

    # Cortesias novas não liberam comandos destrutivos.
    check(
        local_command_parser.parse("sabe desligar") is None,
        "'sabe' não vale para desligar",
    )


def test_answers():

    print("\n[TEST] respostas no jeito do Cosmo, com variação")

    cases = {
        (0, 0): "meia-noite",
        (0, 5): "meia-noite e 5",
        (1, 0): "uma da madrugada em ponto",
        (12, 0): "meio-dia",
        (12, 30): "meio-dia e meia",
        (13, 15): "uma e 15 da tarde",
        (14, 20): "duas e 20 da tarde",
        (19, 30): "sete e meia da noite",
        (9, 7): "nove e 7 da manhã",
    }

    for (hour, minute), expected in cases.items():
        got = clock_phrase(datetime(2026, 12, 6, hour, minute))
        check(got == expected, f"{hour:02d}:{minute:02d} -> {got!r}")

    rng = random.Random(7)
    now = datetime(2026, 12, 6, 14, 20)

    answers = {time_answer(now, rng) for _ in range(30)}

    check(len(answers) >= 3, f"variações da hora: {len(answers)}")
    check(
        all("duas e 20 da tarde" in a for a in answers),
        "toda variação traz a hora certa",
    )
    check(all(len(a) <= 70 for a in answers), "respostas curtas")

    dates = {date_answer(now, rng) for _ in range(20)}
    check(
        all("domingo" in d.lower() and "6 de dezembro" in d for d in dates),
        f"data: {sorted(dates)[0]!r}",
    )
    check(len(dates) >= 2, "variações da data")

    days = {weekday_answer(datetime(2026, 12, 4), rng) for _ in range(20)}
    check(
        all("sexta-feira" in d.lower() for d in days),
        f"dia da semana: {sorted(days)[0]!r}",
    )

    check(local_command_handler.handle("time_now"), "handler responde a hora")
    check(local_command_handler.handle("date_today"), "handler responde a data")
    check(
        local_command_handler.handle("weekday_today"),
        "handler responde o dia da semana",
    )


async def test_no_llm():

    print("\n[TEST] 'que horas são' não chama o LLM")

    from cosmo.cognition.conversation.conversation_manager import conversation_manager
    from cosmo.cognition.response.response_generator import response_generator

    class NoLLM:
        calls = 0

        async def generate(self, messages):
            NoLLM.calls += 1
            return "não devia"

    conversation_manager.clear()

    reply = await response_generator.generate(
        "Cosmo, que horas são?", llm_provider=NoLLM()
    )

    check(NoLLM.calls == 0 and "não devia" not in reply, f"resposta local: {reply!r}")
    check(
        conversation_manager.get_history()[-1]["content"] == reply,
        "vai para o histórico",
    )

    conversation_manager.clear()


def main():

    test_parser()
    test_answers()
    asyncio.run(test_no_llm())

    print("\n[TEST] Hora e data locais validadas com sucesso.")


if __name__ == "__main__":
    main()
