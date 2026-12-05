"""
Testes do Cosmo.

Rodados como módulos (python -m cosmo.tests.test_x), este pacote é
importado antes de qualquer teste: o estado de personalidade vai para
uma pasta temporária, para nenhum teste ler, migrar ou gravar o
data/state/ real (como o COSMO_DB_PATH faz com o banco). Um teste
pode definir COSMO_STATE_DIR antes, se quiser outra pasta.
"""

import atexit
import os
import shutil
import tempfile

if not os.environ.get("COSMO_STATE_DIR"):

    _state_dir = tempfile.mkdtemp(prefix="cosmo_test_state_")

    os.environ["COSMO_STATE_DIR"] = _state_dir

    atexit.register(shutil.rmtree, _state_dir, ignore_errors=True)
