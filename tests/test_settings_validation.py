# cosmo/tests/test_settings_validation.py
#
# F5.6: validação do settings.yaml no boot (erro para tipo/intervalo/
# chave obrigatória; só aviso para chave desconhecida). Teste nativo do
# pytest (F5.7):
#   cd ~/staging-llm && ~/zenith/venv/bin/python -m pytest cosmo/tests/test_settings_validation.py

import copy
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from cosmo.core.config.settings_manager import CONFIG_PATH, config
from cosmo.core.config.validation import (
    CONFIG_ERROR_EXIT_CODE,
    check_settings_or_exit,
    validate_settings,
)


@pytest.fixture
def base():

    with open(CONFIG_PATH, encoding="utf-8") as file:
        return yaml.safe_load(file)


def errors_with(base, change):

    data = copy.deepcopy(base)
    change(data)
    errors, _ = validate_settings(data)
    return errors


def test_current_settings_valid(base):

    assert validate_settings(base) == ([], [])


def test_validation_does_not_change_config():

    snapshot = copy.deepcopy(config.data)
    validate_settings(config.data)
    assert config.data == snapshot


@pytest.mark.parametrize(
    ("section", "key", "value", "prefix"),
    [
        ("audio", "sample_rate", "16000", "audio.sample_rate = '16000'"),
        ("behavior", "enabled", "false", "behavior.enabled"),
        ("webui", "port", 70000, "webui.port"),
        ("logs", "level", "VERBOSE", "logs.level"),
    ],
)
def test_invalid_type_or_range(base, section, key, value, prefix):

    errors = errors_with(base, lambda d: d[section].__setitem__(key, value))
    assert any(e.startswith(prefix) for e in errors), errors


def test_int_accepted_for_float(base):

    assert errors_with(base, lambda d: d["llm"].__setitem__("temperature", 1)) == []


def test_nested_paths(base):

    errors = errors_with(
        base, lambda d: d["llm"]["providers"][0].__setitem__("timeout", -1)
    )
    assert any(e.startswith("llm.providers[0].timeout = -1") for e in errors), errors

    errors = errors_with(
        base,
        lambda d: d["tts"]["emotion_interjection"].__setitem__("probability", 1.5),
    )
    assert any(e.startswith("tts.emotion_interjection.probability") for e in errors)


def test_value_rules(base):

    errors = errors_with(base, lambda d: d["people"].__setitem__("bands", [40, 15, 70]))
    assert any("people.bands" in e for e in errors), errors

    errors = errors_with(
        base,
        lambda d: d["llm"]["providers"][1].__setitem__("reset_timezone", "Marte/X"),
    )
    assert any(e.startswith("llm.providers[1].reset_timezone") for e in errors)

    errors = errors_with(
        base, lambda d: d["llm"]["providers"][0].__setitem__("type", "anthropic")
    )
    assert any(e.startswith("llm.providers[0].type") for e in errors)


def test_required_keys(base):

    errors = errors_with(base, lambda d: d["audio"].pop("sample_rate"))
    assert "audio.sample_rate: chave obrigatória ausente" in errors

    errors = errors_with(
        base,
        lambda d: d["llm"]["providers"][0]["models"].__setitem__(
            1, {"daily_requests": 10}
        ),
    )
    assert any(e.startswith("llm.providers[0].models[1]") for e in errors), errors


def test_unknown_keys_only_warn(base):

    data = copy.deepcopy(base)
    data["tts"]["volumee"] = 3
    data["llm"]["providers"][0]["models"][0]["foo"] = 1
    data["novidade"] = {"x": 1}

    errors, warnings = validate_settings(data)

    assert errors == []
    assert sorted(warnings) == sorted(
        [
            "chave desconhecida no settings.yaml: tts.volumee",
            "chave desconhecida no settings.yaml: llm.providers[0].models[0].foo",
            "chave desconhecida no settings.yaml: novidade",
        ]
    )


def test_boot_exit_code(base):

    assert check_settings_or_exit(base) == []

    data = copy.deepcopy(base)
    data["audio"]["chunk_size"] = 0

    with pytest.raises(SystemExit) as exit_info:
        check_settings_or_exit(data)

    assert exit_info.value.code == CONFIG_ERROR_EXIT_CODE == 78


def test_ignored_configs_removed(base):

    assert "max_conversation_history" not in (base.get("memory") or {})
    assert "database" not in base

    from cosmo.data.database.database import db
    from cosmo.data.database.repositories.log_repository import log_repository

    assert Path(log_repository.database_path) == Path(db.path)


def test_main_stops_on_invalid_settings():

    # Processo próprio: sai antes de importar o bootstrap (sem som).
    code = (
        "from cosmo.core.config.settings_manager import config\n"
        "config.data['audio']['sample_rate'] = -5\n"
        "import cosmo.main\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=Path(__file__).resolve().parents[2],
    )

    assert result.returncode == 78, result.stderr[-500:]
    assert "settings.yaml inválido" in result.stderr
    assert "audio.sample_rate = -5" in result.stderr
    assert "Traceback" not in result.stderr
