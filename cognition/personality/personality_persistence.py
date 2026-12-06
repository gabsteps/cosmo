"""
Personalidade permanente: mudanças nos parâmetros que valem para sempre.

Hoje nada muda os valores em execução (os comandos de voz foram
removidos); a infraestrutura fica pronta para a personalidade
evolutiva, em que os valores mudam por aprendizado e interação, via
ResponseGenerator.apply_personality_change(param, value, reason, source).

data/state/personality_state.json (estado de execução, fora do git):

    {"active_profile": "cosmo", "version": "2.0",
     "updated_at": "...", "parameters": {"humor": 80}}

- "parameters" guarda só os OVERRIDES (parâmetros que já mudaram em
  relação ao perfil), CRUS: um parâmetro que saiu do perfil continua no
  arquivo (pode voltar numa versão futura); o filtro pelo perfil é só
  na mesclagem.
- Arquivo corrompido (vazio, JSON inválido, formato errado) é
  renomeado para personality_state.json.corrupt-<data> e o Cosmo segue
  com os defaults.
- Na carga, os overrides são sempre mesclados sobre os defaults do
  perfil (YAML): chaves que o perfil não tem mais são ignoradas (INFO),
  parâmetros novos do perfil usam o default, valores com clamp 0..100.
- Mudança de versão do perfil muda só os defaults: os ajustes do
  usuário sobrevivem.
- Migração única: estado SEM "version" é o legado da persona 1.x
  (militar). Conforme personality.legacy_state ("discard", padrão, ou
  "keep"), ele é descartado ou mantido e o arquivo é regravado já com
  "version"; depois disso nada é descartado automaticamente.
- Cada alteração também vai para um histórico JSONL
  (personality_history.jsonl, ao lado do estado) para auditoria.
"""

import json
import os

from datetime import datetime, timezone
from pathlib import Path

from cosmo.core.logger.logger_manager import (
    logger
)


BASE_DIR = Path(__file__).resolve().parents[3]

# COSMO_STATE_DIR: pasta de estado alternativa (os testes usam uma
# pasta temporária, como fazem com COSMO_DB_PATH).
STATE_DIR = (
    Path(os.environ["COSMO_STATE_DIR"])
    if os.environ.get("COSMO_STATE_DIR")
    else BASE_DIR / "cosmo" / "data" / "state"
)

STATE_FILE = (
    STATE_DIR
    / "personality_state.json"
)

HISTORY_FILE_NAME = "personality_history.jsonl"

LEGACY_DISCARD = "discard"
LEGACY_KEEP = "keep"


def clamp_parameter(value) -> int:

    return max(0, min(100, int(value)))


def _now() -> str:

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def filter_overrides(
    defaults: dict[str, int],
    saved: dict | None
) -> dict[str, int]:

    """Só os overrides que o perfil conhece, com clamp."""

    valid = {}
    removed = []
    invalid = []

    for key, value in (saved or {}).items():

        if key not in (defaults or {}):
            removed.append(str(key))
            continue

        try:
            valid[key] = clamp_parameter(value)

        except (TypeError, ValueError):
            invalid.append(str(key))

    if removed:
        logger.info(
            "Personalidade: ajustes ignorados (parâmetro não existe mais "
            f"no perfil): {', '.join(sorted(removed))}"
        )

    if invalid:
        logger.warning(
            "Personalidade: ajustes com valor inválido ignorados: "
            f"{', '.join(sorted(invalid))}"
        )

    return valid


def merge_parameters(
    defaults: dict[str, int],
    saved: dict | None
) -> dict[str, int]:

    """Defaults do perfil + overrides válidos (com clamp)."""

    merged = {
        key: clamp_parameter(value)
        for key, value in (defaults or {}).items()
    }

    merged.update(filter_overrides(defaults, saved))

    return merged


class PersonalityPersistence:

    def __init__(
        self,
        state_file: Path | str | None = None,
        history_file: Path | str | None = None
    ):

        self.state_file = Path(state_file) if state_file else STATE_FILE
        self._history_file = Path(history_file) if history_file else None

    @property
    def history_file(self) -> Path:

        # Padrão: ao lado do arquivo de estado.
        return self._history_file or self.state_file.with_name(
            HISTORY_FILE_NAME
        )

    # ---------------------------------------------------------
    # Estado
    # ---------------------------------------------------------

    def read_state(
        self,
        quarantine: bool = False
    ) -> dict | None:

        """
        JSON cru do estado, ou None (ausente/ilegível). Com quarantine,
        um arquivo corrompido é renomeado para .corrupt-<data>.
        """

        if not self.state_file.exists():
            return None

        try:
            with self.state_file.open("r", encoding="utf-8") as file:
                data = json.load(file)

            if not isinstance(data, dict):
                raise ValueError(
                    f"formato inválido ({type(data).__name__})"
                )

        except Exception as error:

            if quarantine:
                self._quarantine(error)
            else:
                logger.warning(
                    f"Estado de personalidade ilegível: {error}"
                )

            return None

        return data

    def _quarantine(self, error) -> None:

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = self.state_file.with_name(
            f"{self.state_file.name}.corrupt-{stamp}"
        )

        try:
            self.state_file.replace(target)
            logger.warning(
                f"Estado de personalidade corrompido ({error}); movido "
                f"para {target.name}. Usando os defaults do perfil."
            )

        except Exception as rename_error:
            logger.warning(
                f"Estado de personalidade corrompido ({error}) e não "
                f"consegui renomear: {rename_error}. Usando os defaults."
            )

    @staticmethod
    def _raw_overrides(parameters) -> dict[str, int]:

        """Overrides crus (todas as chaves), descartando valor inválido."""

        raw = {}

        for key, value in (parameters or {}).items():

            try:
                raw[str(key)] = clamp_parameter(value)

            except (TypeError, ValueError):
                logger.warning(
                    f"Personalidade: ajuste com valor inválido ignorado: {key}"
                )

        return raw

    def load_overrides(
        self,
        active_profile: str,
        profile_version: str,
        defaults: dict[str, int],
        legacy_policy: str = LEGACY_DISCARD
    ) -> dict[str, int]:

        """
        Ajustes do usuário (crus; filtrar com merge_parameters). Faz a
        migração única do estado legado (sem "version").
        """

        data = self.read_state(quarantine=True)

        if data is None:
            return {}

        if data.get("active_profile") != active_profile:
            logger.warning(
                "Estado de personalidade ignorado: é do profile "
                f"{data.get('active_profile')!r}, não de {active_profile!r}"
            )
            return {}

        parameters = data.get("parameters")

        if not isinstance(parameters, dict):
            parameters = {}

        if "version" not in data:
            return self._migrate_legacy(
                active_profile,
                profile_version,
                defaults,
                parameters,
                legacy_policy
            )

        saved_version = str(data.get("version"))

        if saved_version != str(profile_version):
            logger.info(
                f"Perfil de personalidade mudou ({saved_version} -> "
                f"{profile_version}): defaults novos, ajustes do usuário "
                "mantidos"
            )

        return self._raw_overrides(parameters)

    def _migrate_legacy(
        self,
        active_profile: str,
        profile_version: str,
        defaults: dict[str, int],
        parameters: dict,
        legacy_policy: str
    ) -> dict[str, int]:

        policy = str(legacy_policy or LEGACY_DISCARD).strip().lower()

        values = ", ".join(
            f"{key}={value}"
            for key, value in sorted(parameters.items())
        ) or "nenhum"

        if policy == LEGACY_KEEP:
            overrides = self._raw_overrides(parameters)
            logger.info(
                "Estado legado da persona 1.x MANTIDO como ajustes do "
                f"usuário (legacy_state=keep): {values}"
            )

        else:
            if policy != LEGACY_DISCARD:
                logger.warning(
                    f"personality.legacy_state inválido ({legacy_policy!r}); "
                    "usando discard"
                )

            overrides = {}
            logger.info(
                "Estado legado da persona 1.x descartado "
                f"(legacy_state=discard): {values}"
            )

        # Regrava já no formato novo: a migração acontece uma vez só.
        self.save(
            active_profile=active_profile,
            parameters=overrides,
            profile_version=profile_version
        )

        return overrides

    def load_merged(
        self,
        active_profile: str,
        profile_version: str,
        defaults: dict[str, int],
        legacy_policy: str = LEGACY_DISCARD
    ) -> dict[str, int]:

        """Defaults do perfil com os ajustes do usuário por cima."""

        return merge_parameters(
            defaults,
            self.load_overrides(
                active_profile,
                profile_version,
                defaults,
                legacy_policy
            )
        )

    def save(
        self,
        active_profile: str,
        parameters: dict[str, int],
        profile_version: str | None = None
    ) -> bool:

        """Grava os overrides (escrita atômica). True se gravou."""

        try:
            self.state_file.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            data = {
                "active_profile": active_profile,
                "version": str(profile_version or ""),
                "updated_at": _now(),
                "parameters": {
                    key: clamp_parameter(value)
                    for key, value in sorted(parameters.items())
                },
            }

            temp_file = self.state_file.with_suffix(".json.tmp")

            with temp_file.open("w", encoding="utf-8") as file:
                json.dump(data, file, ensure_ascii=False, indent=2)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())

            temp_file.replace(self.state_file)

            self._fsync_directory()

            logger.info(
                f"Estado de personalidade salvo: {self.state_file}"
            )

            return True

        except Exception as error:
            logger.exception(
                f"Falha ao salvar estado de personalidade: {error}"
            )

            return False

    def _fsync_directory(self) -> None:

        """Garante no disco a renomeação (queda de energia)."""

        try:
            fd = os.open(self.state_file.parent, os.O_RDONLY)

        except OSError:
            return

        try:
            os.fsync(fd)

        except OSError:
            pass

        finally:
            os.close(fd)

    # ---------------------------------------------------------
    # Histórico
    # ---------------------------------------------------------

    def record_change(
        self,
        active_profile: str,
        parameter: str,
        previous_value: int | None,
        new_value: int,
        reason: str = "",
        source: str = "",
        profile_version: str | None = None
    ) -> None:

        """
        Uma linha por mudança: quando, o quê, de -> para, de onde veio
        (source: ex. "interaction", "learning", "operator") e por quê.
        """

        entry = {
            "at": _now(),
            "profile": active_profile,
            "version": str(profile_version or ""),
            "parameter": parameter,
            "from": previous_value,
            "to": new_value,
            "source": str(source or "").strip(),
            "reason": str(reason or "").strip(),
        }

        try:
            self.history_file.parent.mkdir(parents=True, exist_ok=True)

            with self.history_file.open("a", encoding="utf-8") as file:
                file.write(json.dumps(entry, ensure_ascii=False) + "\n")

        except Exception as error:
            logger.exception(
                f"Falha ao registrar histórico de personalidade: {error}"
            )

    def read_history(
        self,
        limit: int | None = None
    ) -> list[dict]:

        if not self.history_file.exists():
            return []

        entries = []

        try:
            with self.history_file.open("r", encoding="utf-8") as file:
                for line in file:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue

        except Exception as error:
            logger.exception(
                f"Falha ao ler histórico de personalidade: {error}"
            )
            return []

        if limit is not None:
            entries = entries[-max(0, int(limit)):]

        return entries


personality_persistence = PersonalityPersistence()
