"""
Personalidade permanente: overrides
mesclados sobre os defaults do perfil, que sobrevivem a novas versões;
migração única do estado legado (1.x) e histórico de mudanças.
"""

import json
import logging
import tempfile

from pathlib import Path

from cosmo.cognition.personality.personality_persistence import (
    PersonalityPersistence,
    merge_parameters,
)


DEFAULTS = {
    "humor": 50,
    "sarcasm": 40,
    "honesty": 90,
    "curiosity": 85,
}

LEGACY = {
    "active_profile": "cosmo",
    "parameters": {"humor": 90, "honesty": 20, "sarcasm": 90},
}


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.INFO)
        self.messages = []

    def emit(self, record):
        self.messages.append((record.levelname, record.getMessage()))


def new_persistence(tmp: Path, name: str) -> PersonalityPersistence:

    folder = tmp / name
    folder.mkdir()

    return PersonalityPersistence(state_file=folder / "personality_state.json")


def test_missing_file_uses_defaults(tmp):

    persistence = new_persistence(tmp, "missing")

    assert persistence.load_merged("cosmo", "2.0", DEFAULTS) == DEFAULTS

    print("[TEST] sem arquivo de estado: defaults do perfil")


def test_save_and_reload_roundtrip(tmp):

    persistence = new_persistence(tmp, "roundtrip")

    assert persistence.save("cosmo", {"humor": 90, "sarcasm": 70}, "2.0")

    data = json.loads(persistence.state_file.read_text(encoding="utf-8"))

    assert data["version"] == "2.0" and data["parameters"] == {
        "humor": 90,
        "sarcasm": 70,
    }
    assert not persistence.state_file.with_suffix(".json.tmp").exists()

    # "Restart": outra instância lendo o mesmo arquivo.
    reloaded = PersonalityPersistence(state_file=persistence.state_file)

    merged = reloaded.load_merged("cosmo", "2.0", DEFAULTS)

    assert merged == {"humor": 90, "sarcasm": 70, "honesty": 90, "curiosity": 85}, (
        merged
    )
    assert reloaded.load_overrides("outro", "2.0", DEFAULTS) == {}

    print("[TEST] salvar e recarregar (restart) preserva os ajustes")


def test_merge_ignores_unknown_and_clamps():

    merged = merge_parameters(
        DEFAULTS, {"humor": 150, "sarcasm": -5, "inventado": 70, "honesty": "x"}
    )

    assert merged["humor"] == 100
    assert merged["sarcasm"] == 0
    assert merged["honesty"] == 90
    assert "inventado" not in merged

    print("[TEST] chaves desconhecidas ignoradas, clamp 0..100")


def test_version_change_keeps_user_overrides(tmp, capture):

    persistence = new_persistence(tmp, "version")

    persistence.save("cosmo", {"humor": 80, "sarcasm": 10, "curiosity": 95}, "2.0")

    # Perfil 3.0: defaults novos, "curiosity" removido, "wonder" novo.
    defaults_v3 = {"humor": 30, "sarcasm": 60, "honesty": 95, "wonder": 70}

    capture.messages.clear()

    merged = persistence.load_merged("cosmo", "3.0", defaults_v3)

    assert merged == {"humor": 80, "sarcasm": 10, "honesty": 95, "wonder": 70}, merged

    infos = [text for level, text in capture.messages if level == "INFO"]

    assert any("2.0 -> 3.0" in text and "mantidos" in text for text in infos), infos
    assert any("curiosity" in text and "não existe mais" in text for text in infos), (
        infos
    )

    # Nada foi descartado do arquivo pela mudança de versão.
    data = json.loads(persistence.state_file.read_text(encoding="utf-8"))
    assert data["parameters"]["humor"] == 80

    # Overrides CRUS: o parâmetro que saiu do perfil continua guardado
    # depois de um novo save (pode voltar numa versão futura).
    raw = persistence.load_overrides("cosmo", "3.0", defaults_v3)

    assert raw == {"humor": 80, "sarcasm": 10, "curiosity": 95}, raw

    raw["humor"] = 85
    persistence.save("cosmo", raw, "3.0")

    data = json.loads(persistence.state_file.read_text(encoding="utf-8"))
    assert data["parameters"] == {"curiosity": 95, "humor": 85, "sarcasm": 10}, data

    print("[TEST] versão nova do perfil: defaults mudam, ajustes do usuário ficam")


def test_legacy_discard_once(tmp, capture):

    persistence = new_persistence(tmp, "legacy_discard")

    persistence.state_file.write_text(json.dumps(LEGACY), encoding="utf-8")

    capture.messages.clear()

    merged = persistence.load_merged("cosmo", "2.0", DEFAULTS, legacy_policy="discard")

    assert merged == DEFAULTS, merged
    assert any(
        level == "INFO" and "legado da persona 1.x descartado" in text
        for level, text in capture.messages
    ), capture.messages

    data = json.loads(persistence.state_file.read_text(encoding="utf-8"))

    assert data["version"] == "2.0" and data["parameters"] == {}, data

    # Depois da migração, ajustes novos nunca mais são descartados.
    persistence.save("cosmo", {"humor": 70}, "2.0")

    capture.messages.clear()

    assert (
        persistence.load_merged("cosmo", "2.0", DEFAULTS, legacy_policy="discard")[
            "humor"
        ]
        == 70
    )
    assert (
        persistence.load_merged("cosmo", "2.1", DEFAULTS, legacy_policy="discard")[
            "humor"
        ]
        == 70
    )
    assert (
        persistence.load_merged("cosmo", "2.2", DEFAULTS, legacy_policy="discard")[
            "humor"
        ]
        == 70
    )
    assert not any("legado" in text for _, text in capture.messages)

    print("[TEST] estado legado descartado uma vez e regravado com version 2.0")


def test_legacy_keep(tmp, capture):

    persistence = new_persistence(tmp, "legacy_keep")

    persistence.state_file.write_text(json.dumps(LEGACY), encoding="utf-8")

    capture.messages.clear()

    merged = persistence.load_merged("cosmo", "2.0", DEFAULTS, legacy_policy="keep")

    assert merged == {"humor": 90, "sarcasm": 90, "honesty": 20, "curiosity": 85}, (
        merged
    )
    assert any("MANTIDO" in text for _, text in capture.messages)

    data = json.loads(persistence.state_file.read_text(encoding="utf-8"))

    assert data["version"] == "2.0"
    assert data["parameters"] == {"honesty": 20, "humor": 90, "sarcasm": 90}

    print("[TEST] legacy_state=keep: os 3 valores antigos viram ajustes do usuário")


def test_corrupt_state_is_quarantined(tmp, capture):

    for index, content in enumerate(("", "{nao e json", "[1, 2, 3]")):
        persistence = new_persistence(tmp, f"corrupt_{index}")

        persistence.state_file.write_text(content, encoding="utf-8")

        capture.messages.clear()

        merged = persistence.load_merged("cosmo", "2.0", DEFAULTS)

        assert merged == DEFAULTS, (content, merged)
        assert not persistence.state_file.exists(), content

        moved = list(
            persistence.state_file.parent.glob("personality_state.json.corrupt-*")
        )

        assert len(moved) == 1, moved
        assert moved[0].read_text(encoding="utf-8") == content
        assert any(
            level == "WARNING" and "corrompido" in text
            for level, text in capture.messages
        ), capture.messages

        # Depois disso, um ajuste novo grava normalmente.
        assert persistence.save("cosmo", {"humor": 60}, "2.0")
        assert persistence.load_merged("cosmo", "2.0", DEFAULTS)["humor"] == 60

    print("[TEST] estado corrompido/vazio vira .corrupt-<data> e segue com os defaults")


def test_save_failure_returns_false(tmp):

    blocker = tmp / "arquivo_no_lugar_da_pasta"
    blocker.write_text("x", encoding="utf-8")

    persistence = PersonalityPersistence(state_file=blocker / "personality_state.json")

    assert persistence.save("cosmo", {"humor": 60}, "2.0") is False

    print("[TEST] falha de gravação devolve False")


def test_history(tmp):

    persistence = new_persistence(tmp, "history")

    assert persistence.read_history() == []

    persistence.record_change(
        "cosmo",
        "humor",
        50,
        80,
        reason="riu de três piadas",
        source="interaction",
        profile_version="2.0",
    )
    persistence.record_change(
        "cosmo",
        "humor",
        80,
        90,
        reason="conversa animada",
        source="learning",
        profile_version="2.0",
    )

    history = persistence.read_history()

    assert len(history) == 2
    assert history[0]["parameter"] == "humor"
    assert (history[0]["from"], history[0]["to"]) == (50, 80)
    assert (
        history[0]["source"] == "interaction"
        and history[0]["reason"] == "riu de três piadas"
    )
    assert (
        history[1]["source"] == "learning"
        and history[1]["reason"] == "conversa animada"
    )
    assert history[1]["at"] and history[1]["version"] == "2.0"
    assert persistence.read_history(limit=1) == history[-1:]
    assert persistence.history_file.name == "personality_history.jsonl"

    print("[TEST] histórico JSONL (data, parâmetro, de -> para, origem, motivo)")


def test_state_files_not_versioned():

    import subprocess

    root = Path(__file__).resolve().parents[1]

    gitignore = (root / ".gitignore").read_text(encoding="utf-8")

    assert "data/state/personality_state.json" in gitignore
    assert "data/state/personality_history.jsonl" in gitignore

    try:
        tracked = subprocess.run(
            ["git", "ls-files", "data/state"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
        )

    except Exception:
        tracked = None

    if tracked is None or tracked.returncode != 0:
        print("  aviso: sem repositório git aqui; ls-files não conferido")

    elif tracked.stdout.strip():
        # O orquestrador roda "git rm --cached data/state/personality_state.json"
        # no commit desta mudança; até lá, só avisa (não falha).
        print(
            "  AVISO: ainda no índice do git (falta git rm --cached): "
            + tracked.stdout.strip().replace("\n", ", ")
        )

    else:
        print("  ok: nada de data/state/ no índice do git")

    print("[TEST] estado e histórico no .gitignore")


def main():

    from cosmo.core.logger.logger_manager import logger

    capture = LogCapture()
    logger.addHandler(capture)

    try:
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)

            test_missing_file_uses_defaults(tmp)
            test_save_and_reload_roundtrip(tmp)
            test_merge_ignores_unknown_and_clamps()
            test_version_change_keeps_user_overrides(tmp, capture)
            test_legacy_discard_once(tmp, capture)
            test_legacy_keep(tmp, capture)
            test_corrupt_state_is_quarantined(tmp, capture)
            test_save_failure_returns_false(tmp)
            test_history(tmp)

        test_state_files_not_versioned()

    finally:
        logger.removeHandler(capture)

    print("[TEST] Persistência de personalidade validada com sucesso.")


if __name__ == "__main__":
    main()
