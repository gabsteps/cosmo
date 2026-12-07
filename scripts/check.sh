#!/usr/bin/env bash
# Lint + formatação (ruff) e testes (pytest) do Cosmo (F5.8/F5.7).
#
# Uso: cosmo/scripts/check.sh [argumentos extras do pytest]
#   PYTHON=...    interpretador com as dependências (padrão: <pasta-mãe>/venv)
#   DEVTOOLS=...  pasta de um "pip install --target" com pytest e ruff, para
#                 não instalar no venv de produção (staging: ~/staging/devtools)
#
# Os testes nunca tocam som (aplay falso do tests/conftest.py), não usam
# rede nem chaves e trabalham em cópias do banco; os de hardware ficam
# fora (rode com: scripts/check.sh -m hardware).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="$(dirname "$ROOT")"
PY="${PYTHON:-$BASE/venv/bin/python}"
[ -x "$PY" ] || PY=python3

if [ -n "${DEVTOOLS:-}" ]; then
    export PYTHONPATH="$DEVTOOLS${PYTHONPATH:+:$PYTHONPATH}"
    export PATH="$DEVTOOLS/bin:$PATH"
fi

if "$PY" -m ruff --version >/dev/null 2>&1; then
    RUFF=("$PY" -m ruff)
elif command -v ruff >/dev/null; then
    RUFF=(ruff)
else
    echo "ERRO: ruff não encontrado (pip install pytest==9.2.0 ruff==0.17.6, ou DEVTOOLS=...)" >&2
    exit 2
fi

rc=0

echo "== ruff check"
(cd "$ROOT" && "${RUFF[@]}" check .) || rc=1

echo "== ruff format --check"
(cd "$ROOT" && "${RUFF[@]}" format --check .) || rc=1

echo "== pytest"
(cd "$BASE" && "$PY" -m pytest -q "cosmo/tests" "$@") || rc=1

[ "$rc" = 0 ] && echo "check: ok" || echo "check: FALHOU" >&2
exit "$rc"
