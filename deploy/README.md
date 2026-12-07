# Deploy do Cosmo como serviço systemd (usuário)

Unit de usuário: roda como `zenith`, sem root, com `WorkingDirectory=~/zenith`.
O áudio usa ALSA direto (`~/.asoundrc` -> card 1), então não precisa de sessão gráfica.
O `.env` é lido pelo bootstrap em `~/zenith/cosmo/.env`.

## Instalação numa máquina nova

Dependências de sistema (Ubuntu/Debian; únicas que pedem sudo):

```bash
sudo apt install python3.14 python3.14-venv python3.14-dev build-essential \
    portaudio19-dev alsa-utils v4l-utils curl git
```

- `portaudio19-dev` + `build-essential` + `python3.14-dev`: o pip compila o
  PyAudio e o webrtcvad;
- `alsa-utils`: `aplay` (fala) e `arecord`/`alsamixer` (ajuste do microfone);
- `v4l-utils`: `v4l2-ctl` para inspecionar a câmera (opcional);
- Ollama (camada local do LLM, opcional): instalado à parte, com
  `ollama pull qwen2.5:1.5b` e `qwen2.5:0.5b`.

O repositório fica numa pasta chamada `cosmo` (é o pacote Python) e roda a
partir da pasta-mãe:

```bash
mkdir -p ~/zenith && git clone <repositório> ~/zenith/cosmo
~/zenith/cosmo/scripts/install.sh          # venv em ~/zenith/venv, sem sudo
```

O `install.sh` cria o venv, instala o `requirements.lock` (versões travadas
do venv de produção; o `pyproject.toml` lista as dependências diretas), roda o
`scripts/fetch_models.sh`, cria `data/cache`, `data/logs` e `data/state` e
confere os imports e o `settings.yaml`. Depois crie o `.env` (abaixo) e
instale o serviço.

O banco ainda não nasce sozinho: o código cria só parte das tabelas (memórias,
pessoas, curiosidades, orçamento do LLM); as demais (`events`, `logs`,
`users`, `conversations`...) e os dados de referência vêm do
`data/database/cosmo.db` existente. Numa máquina nova, copie-o de uma
instalação com `sqlite3 <origem> ".backup <destino>"`.

## Modelos

Ficam fora do git (F5.1). O `scripts/fetch_models.sh` baixa só o que falta e
confere o sha256 de tudo (é idempotente):

| Modelo | Caminho |
|---|---|
| Vosk small pt 0.3 (wake word, STT de reserva) | `models/vosk/vosk-model-small-pt-0.3/` |
| Piper faber medium (voz; revisão fixa do piper-voices) | `models/piper/piper/piper-voices/pt/pt_BR/faber/medium/` |
| YuNet 2023mar e SFace 2021dec (rosto) | `models/faces/` |

```bash
~/zenith/cosmo/scripts/fetch_models.sh            # baixa/valida
~/zenith/cosmo/scripts/fetch_models.sh --check    # só valida (sai 1 se faltar algo)
```

Atenção ao atualizar uma cópia antiga: no commit que tirou os modelos do git,
o `git checkout` apaga `models/vosk/` (era versionado). Copie a pasta antes e
devolva depois, ou rode o `fetch_models.sh` depois do checkout.

## Configuração

`core/config/settings.yaml` é validado no boot (`core/config/validation.py`):
chave obrigatória ausente, tipo ou valor fora do intervalo impedem a subida,
com a lista no journal e código de saída 78; chave desconhecida só gera um
WARNING no log. Ao criar uma chave nova, declare-a também em `validation.py`.

O lugar do clima (Open-Meteo) fica no `.env`, fora do git. Sem lat/lon
válidos, o clima só fica desligado:

```bash
COSMO_WEATHER_CITY="Cidade Exemplo, UF"
COSMO_WEATHER_LAT=-12.3456
COSMO_WEATHER_LON=-45.6789
```

## Testes e lint

```bash
cd ~/zenith && cosmo/scripts/check.sh      # ruff check + ruff format --check + pytest
cosmo/scripts/check.sh -k router           # argumentos extras vão para o pytest
cosmo/scripts/check.sh -m hardware         # só os que usam câmera de verdade
```

pytest e ruff são ferramentas de desenvolvimento (versões em
`[project.optional-dependencies] dev` do `pyproject.toml`); para não mexer
no venv de produção, instale-os à parte e aponte com `DEVTOOLS`:

```bash
~/zenith/venv/bin/python -m pip install --target ~/staging/devtools pytest==9.2.0 ruff==0.17.6
PYTHON=~/zenith/venv/bin/python DEVTOOLS=~/staging/devtools cosmo/scripts/check.sh
```

O `tests/conftest.py` isola tudo: banco e estado em cópias temporárias, sem
chaves nem rede (só localhost) e um `aplay` falso no PATH, então nenhum teste
toca som. Os scripts antigos (`python -m cosmo.tests.X`) rodam cada um em
processo próprio, como um item do pytest; arquivos que importam `pytest` são
testes nativos. `test_concurrency_guards` (toca som) nunca roda; os de câmera
têm o marker `hardware` e ficam fora por padrão.

## Pré-requisitos

```bash
# O .env tem a chave da OpenRouter: só o dono lê (hoje está 664).
chmod 600 ~/zenith/cosmo/.env

# Grupos: sem sessão gráfica/login ativo o logind não dá ACL em
# /dev/snd e /dev/video*; o acesso vem só dos grupos audio e video.
id zenith
```

Verificado em 05/12/2026: `zenith` está em `video`, mas **não** em `audio`
(`/dev/snd/*` é `root:audio 660`). Com linger e sem login, microfone e aplay
falham. Corrija antes de habilitar o serviço:

```bash
sudo usermod -aG audio zenith
# o user manager do systemd só pega o grupo novo após reboot
# (ou: sudo systemctl restart user@$(id -u zenith).service)
```

## Instalação do serviço

```bash
mkdir -p ~/.config/systemd/user
cp ~/zenith/cosmo/deploy/cosmo.service ~/.config/systemd/user/cosmo.service
systemctl --user daemon-reload
systemctl --user enable --now cosmo

# Mantém o serviço do usuário rodando sem login (boot e após logout):
sudo loginctl enable-linger zenith
```

Antes de habilitar, garanta que não há outra instância rodando manualmente
(`venv/bin/python -m cosmo.main`): microfone, câmera e porta 8765 são exclusivos.

## Operação

```bash
systemctl --user status cosmo
systemctl --user restart cosmo
systemctl --user stop cosmo        # envia SIGTERM -> desligamento gracioso (até 20s)

journalctl --user -u cosmo -f              # acompanhar ao vivo
journalctl --user -u cosmo -b              # desde o boot
journalctl --user -u cosmo --since "1 hour ago"
```

Logs também ficam em `~/zenith/cosmo/data/logs/cosmo.log` (rotação 5 MB x 3)
e, a partir de WARNING, na tabela `logs` do SQLite.

## Códigos de saída

| Código | Origem | Efeito com `Restart=on-failure` |
|---|---|---|
| 0 | SIGTERM/SIGINT ou comando de voz "desligar" | não reinicia (fica parado) |
| 75 | comando de voz "reiniciar" (`RESTART_EXIT_CODE`, EX_TEMPFAIL) | reinicia após `RestartSec=5` |
| outro ≠ 0 | crash / exceção não tratada | reinicia após `RestartSec=5` |
| 1 | segundo SIGINT/SIGTERM durante o desligamento (saída forçada) | reinicia |
| 78 | `settings.yaml` inválido (F5.6; motivo no journal) | não reinicia (`RestartPreventExitStatus=78`) |

Os dois comandos de voz afetam só o **processo** do Cosmo, não a máquina.
O unit define `COSMO_SUPERVISED=1` e `RestartForceExitStatus=75`. Sem essa
variável (execução manual), o código 75 faz o próprio `main.py` reexecutar
`python -m cosmo.main` depois do shutdown limpo.

Se o desligamento travar (thread presa em LLM, áudio ou síntese), um watchdog
interno força a saída após 15 s (`system.shutdown_watchdog_seconds`), antes do
`TimeoutStopSec=20` do systemd.

## Desinstalar

```bash
systemctl --user disable --now cosmo
rm ~/.config/systemd/user/cosmo.service
systemctl --user daemon-reload
```
