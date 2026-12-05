# Deploy do Cosmo como serviço systemd (usuário)

Unit de usuário: roda como `zenith`, sem root, com `WorkingDirectory=~/zenith`.
O áudio usa ALSA direto (`~/.asoundrc` -> card 1), então não precisa de sessão gráfica.
O `.env` é lido pelo bootstrap em `~/zenith/cosmo/.env`.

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

## Instalação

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
