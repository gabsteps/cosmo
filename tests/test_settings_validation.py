# cosmo/tests/test_settings_validation.py
#
# F5.6: validação do settings.yaml no boot (erro para tipo/intervalo/
# chave obrigatória; só aviso para chave desconhecida).
#   cd ~/staging-llm && ~/zenith/venv/bin/python -m cosmo.tests.test_settings_validation

import copy
import subprocess
import sys
from pathlib import Path

import yaml

from cosmo.core.config.settings_manager import (
    CONFIG_PATH,
    config
)

from cosmo.core.config.validation import (
    CONFIG_ERROR_EXIT_CODE,
    check_settings_or_exit,
    validate_settings
)


def load():

    with open(CONFIG_PATH, encoding="utf-8") as file:
        return yaml.safe_load(file)


def errors_of(data):

    errors, _ = validate_settings(data)
    return errors


def check(condition, label, detail=""):

    if not condition:
        raise AssertionError(f"{label} {detail}")

    print(f"[OK] {label}")


def main():

    base = load()

    # 1. O settings.yaml atual é válido e sem chave desconhecida.
    errors, warnings = validate_settings(base)
    check(errors == [] and warnings == [], "settings.yaml atual válido", f"{errors} {warnings}")

    # 2. Validar não altera os dados (o Config segue entregando o YAML).
    snapshot = copy.deepcopy(config.data)
    validate_settings(config.data)
    check(config.data == snapshot, "validação não altera config.data")

    # 3. Tipo inválido.
    data = copy.deepcopy(base)
    data["audio"]["sample_rate"] = "16000"
    errs = errors_of(data)
    check(any(e.startswith("audio.sample_rate = '16000'") for e in errs), "tipo inválido (str em int)", errs)

    data = copy.deepcopy(base)
    data["behavior"]["enabled"] = "false"
    errs = errors_of(data)
    check(any(e.startswith("behavior.enabled") for e in errs), "\"false\" não vale como bool", errs)

    # 4. Inteiro vale onde se espera float.
    data = copy.deepcopy(base)
    data["llm"]["temperature"] = 1
    check(errors_of(data) == [], "int aceito em campo float")

    # 5. Intervalo inválido (lista de providers e seção aninhada).
    data = copy.deepcopy(base)
    data["llm"]["providers"][0]["timeout"] = -1
    errs = errors_of(data)
    check(any(e.startswith("llm.providers[0].timeout = -1") for e in errs), "intervalo (timeout < 0)", errs)

    data = copy.deepcopy(base)
    data["tts"]["emotion_interjection"]["probability"] = 1.5
    errs = errors_of(data)
    check(any(e.startswith("tts.emotion_interjection.probability") for e in errs), "intervalo (probabilidade > 1)", errs)

    data = copy.deepcopy(base)
    data["webui"]["port"] = 70000
    check(any(e.startswith("webui.port") for e in errors_of(data)), "intervalo (porta)")

    data = copy.deepcopy(base)
    data["people"]["bands"] = [40, 15, 70]
    check(any("people.bands" in e for e in errors_of(data)), "faixas fora de ordem")

    # 6. Valores fora da lista.
    data = copy.deepcopy(base)
    data["llm"]["providers"][1]["reset_timezone"] = "Marte/Olympus"
    check(any(e.startswith("llm.providers[1].reset_timezone") for e in errors_of(data)), "fuso horário inválido")

    data = copy.deepcopy(base)
    data["llm"]["providers"][0]["type"] = "anthropic"
    check(any(e.startswith("llm.providers[0].type") for e in errors_of(data)), "tipo de provider desconhecido")

    data = copy.deepcopy(base)
    data["logs"]["level"] = "VERBOSE"
    check(any(e.startswith("logs.level") for e in errors_of(data)), "nível de log inválido")

    # 7. Chave obrigatória ausente.
    data = copy.deepcopy(base)
    del data["audio"]["sample_rate"]
    errs = errors_of(data)
    check("audio.sample_rate: chave obrigatória ausente" in errs, "obrigatória ausente", errs)

    data = copy.deepcopy(base)
    data["llm"]["providers"][0]["models"][1] = {"daily_requests": 10}
    errs = errors_of(data)
    check(any(e.startswith("llm.providers[0].models[1]") for e in errs), "modelo sem name", errs)

    # 8. Chave desconhecida: só aviso, com o caminho.
    data = copy.deepcopy(base)
    data["tts"]["volumee"] = 3
    data["llm"]["providers"][0]["models"][0]["foo"] = 1
    data["novidade"] = {"x": 1}
    errors, warnings = validate_settings(data)
    check(errors == [], "desconhecida não é erro", errors)
    check(
        sorted(warnings) == sorted([
            "chave desconhecida no settings.yaml: tts.volumee",
            "chave desconhecida no settings.yaml: llm.providers[0].models[0].foo",
            "chave desconhecida no settings.yaml: novidade",
        ]),
        "desconhecida vira aviso com o caminho",
        warnings
    )

    # 9. Boot: erro sai com 78 e a lista; sem erro devolve os avisos.
    check(check_settings_or_exit(base) == [], "boot com config válida")

    data = copy.deepcopy(base)
    data["audio"]["chunk_size"] = 0
    try:
        check_settings_or_exit(data)
        raise AssertionError("deveria sair")
    except SystemExit as exit_:
        check(exit_.code == CONFIG_ERROR_EXIT_CODE == 78, "boot com erro sai com 78")

    # 10. Configs ignoradas removidas (F5.6).
    check("max_conversation_history" not in (base.get("memory") or {}), "memory.max_conversation_history removida")
    check("database" not in base, "database.path removida")

    from cosmo.data.database.database import db
    from cosmo.data.database.repositories.log_repository import log_repository
    check(Path(log_repository.database_path) == Path(db.path), "logs no mesmo banco do Database")

    # 11. main.py não sobe com settings inválido (subprocesso, sem som:
    # sai antes de importar o bootstrap).
    code = (
        "import sys, yaml\n"
        "from cosmo.core.config.settings_manager import config\n"
        "config.data['audio']['sample_rate'] = -5\n"
        "import cosmo.main\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60
    )
    check(
        result.returncode == 78
        and "settings.yaml inválido" in result.stderr
        and "audio.sample_rate = -5" in result.stderr
        and "Traceback" not in result.stderr,
        "main.py para no boot com erro claro",
        f"rc={result.returncode} {result.stderr[-500:]}"
    )

    print("test_settings_validation: OK")


if __name__ == "__main__":

    main()
