"""
pytest do Cosmo (F5.7). Rodar a partir da pasta-mãe do repositório:

    python -m pytest cosmo/tests              # padrão: sem hardware
    python -m pytest cosmo/tests -m hardware  # câmera/microfone de verdade

Dois tipos de arquivo em tests/test_*.py:

- teste nativo (o arquivo importa pytest): coletado normalmente;
- script antigo (python -m cosmo.tests.X, com main()): vira UM item do
  pytest, rodado num processo próprio (os módulos do Cosmo criam
  singletons no import e os scripts mexem na config), como fazia o
  run_tests.sh do staging.

Isolamento, valendo para os dois: banco e estado em cópias temporárias
(COSMO_DB_PATH/COSMO_STATE_DIR), sem chaves de API, rede bloqueada por
proxy inválido (localhost liberado) e um aplay FALSO no início do PATH,
numa pasta "fakebin": nenhum teste toca som.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest


TESTS_DIR = Path(__file__).resolve().parent
COSMO_DIR = TESTS_DIR.parent
BASE_DIR = COSMO_DIR.parent
REAL_DB = COSMO_DIR / "data/database/cosmo.db"

SCRIPT_TIMEOUT_SECONDS = 300

# Scripts que usam hardware de verdade: fora por padrão (-m hardware).
HARDWARE = {
    "test_camera_manager": "abre a câmera de verdade",
    "test_vision_manager": "abre a câmera de verdade",
}

# Nunca roda: toca som de verdade.
NEVER = {
    "test_concurrency_guards": "toca som de verdade (nunca roda no pytest)",
}

API_KEYS = (
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID",
    "OPENROUTER_API_KEY",
)

NO_NETWORK = {
    "HTTP_PROXY": "http://127.0.0.1:9",
    "HTTPS_PROXY": "http://127.0.0.1:9",
    "http_proxy": "http://127.0.0.1:9",
    "https_proxy": "http://127.0.0.1:9",
    "NO_PROXY": "127.0.0.1,localhost",
    "no_proxy": "127.0.0.1,localhost",
}

FAKE_PLAYERS = ("aplay", "paplay", "pw-play", "speaker-test")


# --------------------------------------------------------------------
# Ambiente isolado (montado no import do conftest, antes de qualquer
# módulo do Cosmo ser importado pelos testes nativos).
# --------------------------------------------------------------------

_SESSION_DIR = Path(tempfile.mkdtemp(prefix="cosmo-pytest-"))
FAKEBIN = _SESSION_DIR / "fakebin"
FAKE_PLAYER_LOG = _SESSION_DIR / "fake_aplay.log"


def _make_fakebin() -> None:

    FAKEBIN.mkdir()
    FAKE_PLAYER_LOG.touch()

    for name in FAKE_PLAYERS:
        path = FAKEBIN / name
        path.write_text(
            "#!/bin/sh\n"
            f'echo "$(date +%T) {name} $*" >> "{FAKE_PLAYER_LOG}"\n'
            "cat > /dev/null\n"
            "exit 0\n"
        )
        path.chmod(0o755)


def make_workdir(prefix: str) -> Path:

    """Pasta com cosmo.db (cópia do banco real, se houver) e state/."""

    work = Path(tempfile.mkdtemp(prefix=prefix, dir=_SESSION_DIR))
    (work / "state").mkdir()

    if REAL_DB.exists():
        shutil.copy2(REAL_DB, work / "cosmo.db")

    return work


def isolated_env(work: Path) -> dict:

    env = dict(os.environ)
    env.update(NO_NETWORK)

    for key in API_KEYS:
        env[key] = ""

    env["PATH"] = f"{FAKEBIN}{os.pathsep}{env.get('PATH', '')}"
    env["COSMO_DB_PATH"] = str(work / "cosmo.db")
    env["COSMO_STATE_DIR"] = str(work / "state")
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    return env


_make_fakebin()

# Processo do pytest (testes nativos): o mesmo isolamento.
os.environ.update(isolated_env(make_workdir("native-")))


def fake_player_calls() -> int:

    return len(FAKE_PLAYER_LOG.read_text().splitlines())


def pytest_report_header(config):

    return [
        f"cosmo: banco/estado temporários em {_SESSION_DIR}; "
        f"aplay falso em {FAKEBIN}; rede bloqueada; sem chaves de API",
    ]


def pytest_terminal_summary(terminalreporter):

    terminalreporter.write_line(
        f"cosmo: aplay falso chamado {fake_player_calls()} vez(es) "
        f"(nenhum som real)"
    )


def pytest_unconfigure(config):

    shutil.rmtree(_SESSION_DIR, ignore_errors=True)


# --------------------------------------------------------------------
# Scripts antigos: um item por arquivo, em processo próprio.
# --------------------------------------------------------------------

def _is_native(path: Path) -> bool:

    text = path.read_text(encoding="utf-8")

    return "import pytest" in text


class ScriptFile(pytest.File):

    def collect(self):

        yield ScriptItem.from_parent(self, name=self.path.stem)


class ScriptItem(pytest.Item):

    def __init__(self, **kwargs):

        super().__init__(**kwargs)

        name = self.name

        if name in NEVER:
            self.add_marker(pytest.mark.skip(reason=NEVER[name]))

        if name in HARDWARE:
            self.add_marker(pytest.mark.hardware)

    def runtest(self):

        work = make_workdir(f"{self.name}-")

        try:
            result = subprocess.run(
                [sys.executable, "-m", f"cosmo.tests.{self.name}"],
                cwd=BASE_DIR,
                env=isolated_env(work),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=SCRIPT_TIMEOUT_SECONDS,
            )

        finally:
            shutil.rmtree(work, ignore_errors=True)

        if result.returncode != 0:
            raise ScriptFailed(result)

    def repr_failure(self, excinfo):

        if isinstance(excinfo.value, ScriptFailed):
            result = excinfo.value.result
            output = (result.stdout + result.stderr)[-6000:]
            return f"python -m cosmo.tests.{self.name} saiu com {result.returncode}\n{output}"

        if isinstance(excinfo.value, subprocess.TimeoutExpired):
            return f"python -m cosmo.tests.{self.name}: passou de {SCRIPT_TIMEOUT_SECONDS} s"

        return super().repr_failure(excinfo)

    def reportinfo(self):

        return self.path, 0, f"script {self.name}"


class ScriptFailed(Exception):

    def __init__(self, result):

        super().__init__(f"rc={result.returncode}")
        self.result = result


def pytest_pycollect_makemodule(module_path, parent):

    if module_path.name.startswith("test_") and not _is_native(module_path):
        return ScriptFile.from_parent(parent, path=module_path)

    return None
