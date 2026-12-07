#!/usr/bin/env bash
# Baixa ou valida (sha256) os modelos do Cosmo, que ficam fora do git (F5.1):
#   - Vosk  models/vosk/vosk-model-small-pt-0.3/     (wake word e STT de reserva)
#   - Piper models/piper/piper/piper-voices/pt/pt_BR/faber/medium/  (voz)
#   - YuNet e SFace em models/faces/                  (rosto)
#
# Uso: scripts/fetch_models.sh [--check]
#   sem argumento: baixa só o que falta ou não confere;
#   --check: só valida, não baixa nada (sai com 1 se faltar algo).
#
# Idempotente: arquivo presente com o sha256 certo não é tocado. O download
# vai para um temporário e só substitui o destino depois de conferido.
# Precisa de: curl, sha256sum e python3 (para abrir o zip do Vosk).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODELS="$ROOT/models"

CHECK=0
case "${1:-}" in
    --check) CHECK=1 ;;
    "") ;;
    *) echo "uso: $0 [--check]" >&2; exit 2 ;;
esac

FAIL=0

rel() { echo "${1#"$ROOT"/}"; }

sha_ok() {
    [ -f "$1" ] && [ "$(sha256sum "$1" | cut -d' ' -f1)" = "$2" ]
}

download() {  # url destino_temporario
    curl -fL --retry 3 --connect-timeout 20 -sS -o "$2" "$1"
}

# Arquivo único: destino, sha256, url.
fetch_file() {
    local dest=$1 sha=$2 url=$3
    if sha_ok "$dest" "$sha"; then
        echo "ok       $(rel "$dest")"
        return 0
    fi
    if [ "$CHECK" = 1 ]; then
        if [ -f "$dest" ]; then
            echo "DIFERE   $(rel "$dest") (sha256 não confere)"
        else
            echo "FALTA    $(rel "$dest")"
        fi
        FAIL=1
        return 0
    fi
    echo "baixando $(rel "$dest")"
    mkdir -p "$(dirname "$dest")"
    local tmp="$dest.part"
    rm -f "$tmp"
    if ! download "$url" "$tmp"; then
        rm -f "$tmp"
        echo "ERRO: download falhou: $url" >&2
        FAIL=1
        return 0
    fi
    if ! sha_ok "$tmp" "$sha"; then
        rm -f "$tmp"
        echo "ERRO: sha256 não confere: $url" >&2
        FAIL=1
        return 0
    fi
    mv -f "$tmp" "$dest"
}

# --- Vosk (pt, small 0.3): zip com 14 arquivos, conferidos um a um -------
VOSK_NAME=vosk-model-small-pt-0.3
VOSK_DIR="$MODELS/vosk/$VOSK_NAME"
VOSK_URL="https://alphacephei.com/vosk/models/$VOSK_NAME.zip"
VOSK_ZIP_SHA=6e1ce909032e1afa7a88e68a3d628ecafff302bdf195befab308826c395e93b7
VOSK_FILES_SHA="\
ca8970bc50b8ae2452749f75f5a12049e511075f9fc3f63acc1526c280a33748  ./disambig_tid.int
3e10e43ec01cf8d968bcc24c626a2eae2bfa77863bee82f36a554854afa1f147  ./final.mdl
d81023936f5557c06930802b1db4880f56d6ac51b16ed4e5060ceba06895442c  ./Gr.fst
8b45be1fa72913d61e37ac0b411177803848f4cda7728f74139b39acd1c0cf36  ./HCLr.fst
28dcdc395b13a2085d20f7a2e850ef7e5216ba33ded76391b9690dd60f5143de  ./ivector/final.dubm
9345786636c358c9539591da71fb685ae82d8a96ce5de533fb8ac5fdafa965f0  ./ivector/final.ie
e310571390a3183718fce914bb022d297777c7ed860892a1812b576a698ec420  ./ivector/final.mat
8848c2dcf9919fbb3db574cbce59f980c3b11107c29adfa1fc42a4faed27e1a8  ./ivector/global_cmvn.stats
a2f3571754b64297cb7efb2e7ca3df61995c5a45fcbb97188f90613552bb2dfe  ./ivector/online_cmvn.conf
9f0c5f7c82d18eaf25d8bce470efa9f7741f88411fe428774bc0a9bb69a24756  ./ivector/splice.conf
d3d4c517da7e6d02ed85803eebf77bca3f7f48c9ab6dc035013250b36187f274  ./mfcc.conf
dc207b906747b59e9e3da0af30e8f8d6712c9897ad7df06929d4b2cae7ee13f1  ./phones.txt
85353085fa2096ef12cac654fa9534b186bef9b56a61f544da3ebfbd006b78bb  ./README
b8f981d84d8765fb15003ac54ec0f9599efa65a00d6d4d60086e5969ad45ff01  ./word_boundary.int"

vosk_dir_ok() {
    [ -d "$1" ] && (cd "$1" && echo "$VOSK_FILES_SHA" | sha256sum -c --quiet --status -)
}

fetch_vosk() {
    if vosk_dir_ok "$VOSK_DIR"; then
        echo "ok       $(rel "$VOSK_DIR")/ (14 arquivos)"
        return 0
    fi
    if [ "$CHECK" = 1 ]; then
        echo "FALTA    $(rel "$VOSK_DIR")/ (ausente ou sha256 não confere)"
        FAIL=1
        return 0
    fi
    echo "baixando $(rel "$VOSK_DIR")/"
    mkdir -p "$MODELS/vosk"
    local tmp
    tmp="$(mktemp -d "$MODELS/vosk/.fetch.XXXXXX")"
    if ! download "$VOSK_URL" "$tmp/m.zip" || ! sha_ok "$tmp/m.zip" "$VOSK_ZIP_SHA"; then
        rm -rf "$tmp"
        echo "ERRO: download do Vosk falhou ou sha256 não confere: $VOSK_URL" >&2
        FAIL=1
        return 0
    fi
    python3 -I -m zipfile -e "$tmp/m.zip" "$tmp/x"
    if ! vosk_dir_ok "$tmp/x/$VOSK_NAME"; then
        rm -rf "$tmp"
        echo "ERRO: arquivos do zip do Vosk não conferem" >&2
        FAIL=1
        return 0
    fi
    rm -rf "$VOSK_DIR"
    mv "$tmp/x/$VOSK_NAME" "$VOSK_DIR"
    rm -rf "$tmp"
}

fetch_vosk

# --- Piper: voz faber medium, fixada na revisão usada em produção -------
# (o arquivo do "main" do Hugging Face mudou depois; esta é a voz atual).
PIPER_REV=b710b0ba0740da88dc36e1ab8fa6b310d43a3a48
PIPER_BASE="https://huggingface.co/rhasspy/piper-voices/resolve/$PIPER_REV/pt/pt_BR/faber/medium"
PIPER_DIR="$MODELS/piper/piper/piper-voices/pt/pt_BR/faber/medium"
fetch_file "$PIPER_DIR/pt_BR-faber-medium.onnx" \
    858555e3a064209c57088fe6bd70c4c3dc54d03eaa00c45d5ecaf43a33f95aa7 \
    "$PIPER_BASE/pt_BR-faber-medium.onnx"
fetch_file "$PIPER_DIR/pt_BR-faber-medium.onnx.json" \
    7e694de195ae3fc36dd732c445eb04fb49b649854893cb5506b978f0d50a1d6f \
    "$PIPER_BASE/pt_BR-faber-medium.onnx.json"

# --- Rosto (F4.1): YuNet (detecção) e SFace (reconhecimento) -----------
ZOO="https://github.com/opencv/opencv_zoo/raw/main/models"
fetch_file "$MODELS/faces/face_detection_yunet_2023mar.onnx" \
    8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4 \
    "$ZOO/face_detection_yunet/face_detection_yunet_2023mar.onnx"
fetch_file "$MODELS/faces/face_recognition_sface_2021dec.onnx" \
    0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79 \
    "$ZOO/face_recognition_sface/face_recognition_sface_2021dec.onnx"

if [ "$FAIL" != 0 ]; then
    echo "modelos: há pendências (veja acima)" >&2
    exit 1
fi
echo "modelos: ok"
