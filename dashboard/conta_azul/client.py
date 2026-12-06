"""Cliente HTTP API Conta Azul v1."""

from __future__ import annotations

import time
from datetime import date
from typing import Any

import requests

from dashboard.conta_azul.config import ContaAzulCredentials, credenciais_da_empresa, gravar_tokens
from dashboard.models import ContaAzulConfig

API_BASE = 'https://api-v2.contaazul.com'


class ContaAzulAPIError(Exception):
    pass


class ContaAzulClient:
    def __init__(self, creds: ContaAzulCredentials):
        self.creds = creds

    @classmethod
    def para_empresa(cls, empresa) -> ContaAzulClient:
        creds = credenciais_da_empresa(empresa)
        if not creds:
            raise ContaAzulAPIError('Conta Azul não configurada para esta empresa.')
        return cls(creds)

    def _config(self) -> ContaAzulConfig | None:
        if not self.creds.config_id:
            return None
        return ContaAzulConfig.objects.filter(pk=self.creds.config_id).first()

    def _garantir_token(self, *, forcar_renovacao: bool = False) -> str:
        from django.utils import timezone

        from dashboard.conta_azul.oauth import ContaAzulOAuthError, renovar_access_token

        token = self.creds.access_token
        expira = self.creds.token_expira_em
        if not forcar_renovacao and token and expira and expira > timezone.now():
            return token
        if not self.creds.refresh_token:
            raise ContaAzulAPIError(
                'Conta Azul não conectada ou sessão expirada. '
                'Abra Configuração Conta Azul e clique em Conectar/Reconectar '
                '(ou cole o código manual em ambiente DEV).'
            )
        cfg = self._config()
        if not cfg:
            raise ContaAzulAPIError('Configuração não encontrada para renovar token.')
        try:
            payload = renovar_access_token(cfg, self.creds.refresh_token)
        except ContaAzulOAuthError as exc:
            raise ContaAzulAPIError(
                f'Não foi possível renovar o token ({exc}). Clique em Reconectar na configuração.'
            ) from exc
        gravar_tokens(
            cfg,
            access_token=payload.get('access_token', ''),
            refresh_token=payload.get('refresh_token', self.creds.refresh_token),
            expires_in=int(payload.get('expires_in', 3600)),
        )
        self.creds = credenciais_da_empresa(cfg.empresa)
        if not self.creds or not self.creds.access_token:
            raise ContaAzulAPIError('Falha ao renovar token.')
        return self.creds.access_token

    def _request(self, method: str, path: str, **kwargs) -> Any:
        timeout = kwargs.pop('timeout', 45)
        token = self._garantir_token()
        url = f'{API_BASE}{path}'
        headers = kwargs.pop('headers', {})
        headers['Authorization'] = f'Bearer {token}'
        resp = None
        for tentativa in range(6):
            resp = requests.request(method, url, headers=headers, timeout=timeout, **kwargs)
            if resp.status_code == 401 and tentativa == 0:
                token = self._garantir_token(forcar_renovacao=True)
                headers['Authorization'] = f'Bearer {token}'
                continue
            if resp.status_code in (429, 503) and tentativa < 5:
                espera = min(60, 2 ** tentativa + 1)
                time.sleep(espera)
                continue
            break
        assert resp is not None
        if resp.status_code >= 400:
            msg = resp.text[:500]
            if resp.status_code == 401 and 'ERP' in msg:
                raise ContaAzulAPIError(
                    'Conta Azul recusou o token (401): na autorização OAuth use o e-mail e senha '
                    'do ERP da empresa (ex.: Medicinarte em app.contaazul.com), não o login do '
                    'portal de desenvolvedor (DEV-Wes). Desconecte, reconecte escolhendo a empresa '
                    'correta e tente sincronizar de novo.'
                )
            if resp.status_code == 429:
                raise ContaAzulAPIError(
                    f'Conta Azul: limite de requisições por minuto (429). '
                    f'Aguarde ~1 minuto sem sincronizar e abra esta página de novo. '
                    f'Detalhe: {msg[:200]}'
                )
            raise ContaAzulAPIError(f'{method} {path} → {resp.status_code}: {msg}')
        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    def get(self, path: str, params: dict | None = None) -> Any:
        return self._request('GET', path, params=params or {})

    def paginar_todos(self, path: str, params: dict | None = None, *, chave_itens: str = 'itens') -> list:
        params = dict(params or {})
        params.setdefault('pagina', 1)
        params.setdefault('tamanho_pagina', 100)
        todos: list = []
        pagina = int(params.get('pagina', 1))
        while True:
            data = self.get(path, params)
            itens = data.get(chave_itens) or data.get('data') or []
            if isinstance(itens, list):
                todos.extend(itens)
            total = data.get('itens_totais') or data.get('total') or len(todos)
            if len(todos) >= int(total) or not itens:
                break
            pagina += 1
            params['pagina'] = pagina
            time.sleep(0.12)
        return todos

    def buscar_categorias(self, **filtros) -> list:
        filtros.setdefault('apenas_filhos', False)
        return self.paginar_todos('/v1/categorias', filtros)

    def buscar_categorias_dre(self) -> dict:
        return self.get('/v1/financeiro/categorias-dre')

    def buscar_centros_custo(self, **filtros) -> list:
        return self.paginar_todos('/v1/centro-de-custo', filtros)

    def buscar_contas_financeiras(self, **filtros) -> list:
        filtros.setdefault('apenas_ativo', True)
        return self.paginar_todos('/v1/conta-financeira', filtros)

    def buscar_saldo_atual_conta(self, conta_id: str) -> dict:
        cid = (conta_id or '').strip()
        if not cid:
            return {}
        return self.get(f'/v1/conta-financeira/{cid}/saldo-atual')

    def buscar_receitas(self, **filtros) -> list:
        return self.paginar_todos(
            '/v1/financeiro/eventos-financeiros/contas-a-receber/buscar',
            filtros,
        )

    def buscar_parcela_por_id(self, parcela_id: str) -> dict:
        pid = (parcela_id or '').strip()
        if not pid:
            return {}
        data = self.get(f'/v1/financeiro/eventos-financeiros/parcelas/{pid}')
        return data if isinstance(data, dict) else {}

    def buscar_despesas(self, **filtros) -> list:
        return self.paginar_todos(
            '/v1/financeiro/eventos-financeiros/contas-a-pagar/buscar',
            filtros,
        )

    def buscar_transferencias(self, **filtros) -> list:
        filtros = dict(filtros)
        if 'data_de' in filtros and 'data_inicio' not in filtros:
            filtros['data_inicio'] = filtros.pop('data_de')
        if 'data_ate' in filtros and 'data_fim' not in filtros:
            filtros['data_fim'] = filtros.pop('data_ate')
        return self.paginar_todos(
            '/v1/financeiro/transferencias',
            filtros,
        )

    def buscar_pessoas(self, tipo_perfil: str, **filtros) -> list:
        filtros = dict(filtros)
        filtros['tipo_perfil'] = tipo_perfil
        filtros.setdefault('com_endereco', True)
        return self.paginar_todos('/v1/pessoas', filtros)

    def buscar_clientes(self, **filtros) -> list:
        return self.buscar_pessoas('Cliente', **filtros)

    def buscar_fornecedores(self, **filtros) -> list:
        return self.buscar_pessoas('Fornecedor', **filtros)

    def testar_conexao(self) -> dict:
        return self.get('/v1/categorias', {'pagina': 1, 'tamanho_pagina': 1})

    def buscar_servicos(self, **filtros) -> list:
        return self.paginar_todos('/v1/servicos', filtros)

    def buscar_servico_por_id(self, servico_id: str) -> dict:
        sid = (servico_id or '').strip()
        if not sid:
            return {}
        data = self.get(f'/v1/servicos/{sid}')
        return data if isinstance(data, dict) else {}

    def buscar_vendas(self, *, data_de: date, data_ate: date, **filtros) -> list:
        params = dict(filtros)
        params['data_inicio'] = data_de.isoformat()
        params['data_fim'] = data_ate.isoformat()
        params.setdefault('pagina', 1)
        params.setdefault('tamanho_pagina', 50)
        todos: list = []
        while True:
            data = self.get('/v1/venda/busca', params)
            if not isinstance(data, dict):
                break
            itens = data.get('itens') or []
            if isinstance(itens, list):
                todos.extend(itens)
            total = data.get('total_itens') or data.get('itens_totais') or data.get('total')
            if total is not None and len(todos) >= int(total):
                break
            if not itens:
                break
            params['pagina'] = int(params.get('pagina', 1)) + 1
        return todos

    def buscar_venda_por_id(self, venda_id: str) -> dict:
        vid = (venda_id or '').strip()
        if not vid:
            return {}
        data = self.get(f'/v1/venda/{vid}')
        return data if isinstance(data, dict) else {}

    def buscar_itens_venda(self, venda_id: str) -> Any:
        vid = (venda_id or '').strip()
        if not vid:
            return []
        data = self.get(f'/v1/venda/{vid}/itens')
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ('itens', 'items', 'data', 'content'):
                val = data.get(key)
                if isinstance(val, list):
                    return val
            return data
        return []

    def atualizar_servico(self, servico_id: str, payload: dict) -> dict:
        sid = (servico_id or '').strip()
        if not sid:
            raise ContaAzulAPIError('ID do serviço não informado.')
        headers = {'Content-Type': 'application/json'}
        return self._request('PATCH', f'/v1/servicos/{sid}', json=payload, headers=headers)

    def buscar_notas_fiscais_servico(
        self,
        *,
        data_de: date,
        data_ate: date,
        numero_nfse_inicial: int | None = None,
        numero_nfse_final: int | None = None,
        **filtros,
    ) -> list:
        """Uma janela de competência (máx. 15 dias), com paginação CA."""
        params = dict(filtros)
        params['data_competencia_de'] = data_de.isoformat()
        params['data_competencia_ate'] = data_ate.isoformat()
        if numero_nfse_inicial is not None and numero_nfse_final is not None:
            params['numero_nfse_inicial'] = int(numero_nfse_inicial)
            params['numero_nfse_final'] = int(numero_nfse_final)
        params.setdefault('pagina', 1)
        params.setdefault('tamanho_pagina', 100)
        todos: list = []
        pagina = int(params.get('pagina', 1))
        for _ in range(200):
            params['pagina'] = pagina
            data = self.get('/v1/notas-fiscais-servico', params)
            if not isinstance(data, dict):
                break
            itens = data.get('itens') or []
            if not isinstance(itens, list):
                break
            todos.extend(itens)
            pag = data.get('paginacao') or {}
            total_paginas = pag.get('total_paginas')
            if total_paginas is not None and pagina >= int(total_paginas):
                break
            total = pag.get('total_itens')
            if total is None:
                total = data.get('itens_totais') or data.get('total')
            if not itens:
                break
            if total is not None and len(todos) >= int(total):
                break
            pagina += 1
        return todos
