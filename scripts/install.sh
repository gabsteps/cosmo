#!/usr/bin/env bash
# Instalação do Cosmo numa máquina nova (F5.2), sem sudo:
#   1. cria o venv (padrão: <pasta-mãe>/venv, como em produção);
#   2. instala as dependências travadas (requirements.lock);
#   3. baixa/valida os modelos (scripts/fetch_models.sh);
#   4. cria as pastas de execução (data/cache, data/logs, data/state).
#
# Uso: cosmo/scripts/install.sh [caminho_do_venv]
#   PYTHON=python3.14  interpretador usado para criar o venv.
#
# O repositório precisa estar numa pasta chamada "cosmo" (é o pacote):
#   mkdir -p ~/zenith && git clone <repo> ~/zenith/cosmo
#   ~/zenith/cosmo/scripts/install.sh
# Antes, instale as dependências de sistema (com sudo, à parte):
# ver "Instalação numa máquina nova" em deploy/README.md.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="$(dirname "$ROOT")"
VENV="${1:-$BASE/venv}"
PY="${PYTHON:-python3.14}"

if [ "$(basename "$ROOT")" != cosmo ]; then
    echo "ERRO: o repositório precisa estar numa pasta chamada 'cosmo' (está em $ROOT)" >&2
    exit 1
fi

if ! command -v "$PY" >/dev/null; then
    echo "ERRO: $PY não encontrado (o Cosmo usa Python >= 3.14; use PYTHON=...)" >&2
    exit 1
fi
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 14) else 1)' || {
    echo "ERRO: $PY é anterior ao 3.14" >&2
    exit 1
}

# Dependências de sistema: só avisa (a instalação delas pede sudo).
missing=()
command -v aplay >/dev/null || missing+=("alsa-utils (aplay)")
command -v curl >/dev/null || missing+=("curl")
command -v gcc >/dev/null || missing+=("build-essential (gcc)")
if command -v pkg-config >/dev/null; then
    pkg-config --exists portaudio-2.0 || missing+=("portaudio19-dev")
fi
if [ ${#missing[@]} -gt 0 ]; then
    echo "AVISO: parecem faltar pacotes de sistema: ${missing[*]}" >&2
    echo "       (ver deploy/README.md; o pip pode falhar no PyAudio/webrtcvad)" >&2
fi

if [ ! -x "$VENV/bin/python" ]; then
    echo "criando o venv em $VENV"
    "$PY" -m venv "$VENV"
fi

echo "instalando as dependências (requirements.lock)"
"$VENV/bin/python" -m pip install --disable-pip-version-check -q \
    -r "$ROOT/requirements.lock"

"$ROOT/scripts/fetch_models.sh"

mkdir -p "$ROOT/data/cache/audio" "$ROOT/data/cache/vision" \
    "$ROOT/data/logs" "$ROOT/data/state"

# Confere que as dependências importam e que o settings.yaml é válido.
(cd "$BASE" && "$VENV/bin/python" -c '
import cv2, fastapi, httpx, jinja2, numpy, piper, psutil, pyaudio
import uvicorn, vosk, webrtcvad, yaml, dotenv
from cosmo.core.config.settings_manager import config
from cosmo.core.config.validation import validate_settings
errors, warnings = validate_settings(config.data)
for w in warnings: print("AVISO:", w)
if errors:
    raise SystemExit("settings.yaml inválido:\n  " + "\n  ".join(errors))
print("dependências e settings.yaml: ok")
')

if [ ! -f "$ROOT/data/database/cosmo.db" ]; then
    echo
    echo "AVISO: falta o $ROOT/data/database/cosmo.db. O código ainda não cria"
    echo "  as tabelas base (events, logs, users, conversations...) nem os dados"
    echo "  de referência: copie o banco de uma instalação existente, com"
    echo "  sqlite3 <origem>/cosmo.db \".backup <destino>/cosmo.db\""
fi

if [ ! -f "$ROOT/.env" ]; then
    echo
    echo "Falta o $ROOT/.env (chmod 600) com as chaves dos providers:"
    echo "  GROQ_API_KEY, GEMINI_API_KEY, CLOUDFLARE_API_TOKEN,"
    echo "  CLOUDFLARE_ACCOUNT_ID, OPENROUTER_API_KEY"
    echo "Sem chaves, usa só o Ollama local (se instalado) e as falas prontas."
fi

echo
echo "instalação concluída. Rodar: cd $BASE && $VENV/bin/python -m cosmo.main"
echo "Serviço systemd de usuário: deploy/README.md"
