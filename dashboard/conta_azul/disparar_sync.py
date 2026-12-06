"""Dispara sincronização Conta Azul sem morrer no worker Gunicorn (Render)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)


def _opcoes_para_json(opcoes: dict) -> dict:
    out: dict = {}
    for chave, val in opcoes.items():
        if isinstance(val, date):
            out[chave] = val.isoformat()
        else:
            out[chave] = val
    return out


def executar_sync_conta_azul(empresa_id: int, opcoes: dict) -> None:
    """Executa sync no processo atual (com conexão DB limpa)."""
    from django.db import OperationalError, close_old_connections

    from dashboard.conta_azul.sync import (
        mensagem_sync_para_usuario,
        sincronizar_conta_azul,
    )
    from dashboard.conta_azul.client import ContaAzulAPIError
    from dashboard.conta_azul.sync_result_cache import gravar_mensagem_sync
    from empresa.models import Empresa

    close_old_connections()
    try:
        empresa = Empresa.objects.get(pk=empresa_id)
        resultado = sincronizar_conta_azul(empresa, **opcoes)
        nivel, texto = mensagem_sync_para_usuario(resultado)
        gravar_mensagem_sync(empresa_id, nivel, texto)
    except ContaAzulAPIError as exc:
        gravar_mensagem_sync(empresa_id, 'error', f'Conta Azul: {exc}')
        logger.warning('Sync Conta Azul — API (empresa=%s): %s', empresa_id, exc)
    except OperationalError as exc:
        gravar_mensagem_sync(
            empresa_id,
            'error',
            'Conexão com o banco caiu durante a sincronização (comum no Render em períodos '
            'longos). Aguarde 1 minuto e sincronize de novo — o job pode ter gravado parte dos dados. '
            f'Detalhe: {exc}',
        )
        logger.warning('Sync Conta Azul — DB (empresa=%s): %s', empresa_id, exc)
    except Exception as exc:
        gravar_mensagem_sync(empresa_id, 'error', f'Sincronização Conta Azul falhou: {exc}')
        logger.exception('Falha na sincronização Conta Azul (empresa=%s)', empresa_id)
    finally:
        close_old_connections()


def _processo_filho_sync(empresa_id: int, opcoes_path: str) -> None:
    import django

    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'SaudeFinanceira.settings')
    django.setup()
    try:
        with open(opcoes_path, encoding='utf-8') as f:
            bruto = json.load(f)
        opcoes: dict = {}
        for chave, val in bruto.items():
            if chave in ('data_de', 'data_ate') and val:
                opcoes[chave] = date.fromisoformat(str(val))
            else:
                opcoes[chave] = val
        executar_sync_conta_azul(empresa_id, opcoes)
    finally:
        try:
            Path(opcoes_path).unlink(missing_ok=True)
        except OSError:
            pass


def disparar_sync_conta_azul(empresa_id: int, opcoes: dict) -> None:
    """
    No Render, roda em subprocess (thread daemon morre ao fim do request).
    Localmente, thread em background.
    """
    usar_subprocess = os.environ.get('RENDER', '').lower() in ('1', 'true', 'yes')

    if usar_subprocess:
        fd, opcoes_path = tempfile.mkstemp(suffix='.ca_sync.json', prefix=f'ca{empresa_id}_')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(_opcoes_para_json(opcoes), f)
        except Exception:
            os.close(fd)
            raise
        manage_dir = Path(__file__).resolve().parents[2]
        subprocess.Popen(
            [
                sys.executable,
                'manage.py',
                'sync_conta_azul_job',
                f'--empresa-id={empresa_id}',
                f'--opcoes-json={opcoes_path}',
            ],
            cwd=str(manage_dir),
            start_new_session=True,
            close_fds=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        logger.info('Sync Conta Azul subprocess empresa=%s arquivo=%s', empresa_id, opcoes_path)
        return

    threading.Thread(
        target=executar_sync_conta_azul,
        args=(empresa_id, opcoes),
        daemon=True,
        name=f'ca-sync-{empresa_id}',
    ).start()