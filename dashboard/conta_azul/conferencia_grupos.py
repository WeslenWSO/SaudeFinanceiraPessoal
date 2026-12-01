"""Conferência Conta Azul × SF local — totais por grupo (regime de caixa)."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from django.db.models import Q, Sum

from categoria.models import Categoria
from contasapagar.models import ContasaPagar
from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
from dashboard.conta_azul.sync import (
    _item_financeiro_pago,
    _params_busca_despesas,
    _total_pago_liquido_item,
)


def _cap_empresa_q(empresa):
    return Q(empresa=empresa) | Q(empresa__isnull=True, fornecedor__empresa=empresa)


def _prefixo_grupo(nome: str) -> str:
    """Chave comparável (ex.: '4.01' de '4.01 IMPOSTOS SOBRE SERVIÇOS')."""
    t = (nome or '').strip().upper()
    if not t:
        return 'SEM GRUPO'
    m = re.match(r'^(\d+(?:\.\d+)*)', t.replace('-', ' '))
    if m:
        return m.group(1)
    token = t.split()[0] if t.split() else 'SEM GRUPO'
    return token[:20]


def _rotulo_grupo(nome: str) -> str:
    return (nome or '').strip().upper() or 'SEM GRUPO'


@dataclass
class TituloDiff:
    parcela_id: str
    valor_ca: Decimal
    valor_sf: Decimal
    descricao: str
    grupo: str


@dataclass
class LinhaGrupo:
    chave: str
    rotulo: str
    total_ca: Decimal = Decimal('0')
    total_sf: Decimal = Decimal('0')
    so_ca: list[TituloDiff] = field(default_factory=list)
    so_sf: list[TituloDiff] = field(default_factory=list)
    valor_dif: list[TituloDiff] = field(default_factory=list)

    @property
    def diferenca(self) -> Decimal:
        return self.total_ca - self.total_sf


def _mapa_categorias_ca(empresa) -> dict[str, Categoria]:
    return {
        (c.conta_azul_id or '').strip().lower(): c
        for c in Categoria.objects.filter(empresa=empresa).exclude(conta_azul_id='')
    }


def _grupo_do_item_ca(empresa, item: dict, cache_cat: dict[str, Categoria]) -> str:
    ca_id = ''
    cats = item.get('categorias') or []
    if cats and isinstance(cats[0], dict):
        ca_id = str(cats[0].get('id') or '').strip().lower()
    if not ca_id:
        ca_id = str(item.get('id_categoria') or item.get('categoria_id') or '').strip().lower()
    cat = cache_cat.get(ca_id) if ca_id else None
    if cat and (cat.grupo or '').strip():
        return _rotulo_grupo(cat.grupo)
    if cat:
        return _rotulo_grupo(cat.nome)
    if cats and isinstance(cats[0], dict):
        nome = str(cats[0].get('nome') or cats[0].get('descricao') or '').strip()
        if nome:
            return _rotulo_grupo(nome)
    return 'SEM GRUPO'


def _titulos_ca_pagos(
    empresa,
    client: ContaAzulClient,
    data_de: date,
    data_ate: date,
) -> dict[str, dict]:
    """parcela_id -> {valor, grupo, desc}"""
    cache_cat = _mapa_categorias_ca(empresa)
    try:
        itens = client.buscar_despesas(**_params_busca_despesas(data_de, data_ate, por_pagamento=True))
    except ContaAzulAPIError:
        raise
    mapa: dict[str, dict] = {}
    for item in itens:
        pid = str(item.get('id') or item.get('id_parcela') or '').strip()
        if not pid or not _item_financeiro_pago(item):
            continue
        v = _total_pago_liquido_item(item)
        if v <= 0:
            continue
        grupo = _grupo_do_item_ca(empresa, item, cache_cat)
        mapa[pid] = {
            'valor': v,
            'grupo': grupo,
            'desc': (item.get('descricao') or '')[:80],
        }
    return mapa


def _titulos_sf_pagos(empresa, data_de: date, data_ate: date) -> dict[str, dict]:
    mapa: dict[str, dict] = {}
    qs = (
        ContasaPagar.objects.filter(
            _cap_empresa_q(empresa),
            conta_azul_parcela_id__gt='',
            status='pago',
            dtPag__gte=data_de,
            dtPag__lte=data_ate,
            valorPago__gt=0,
        )
        .select_related('categoria')
    )
    for cap in qs:
        pid = cap.conta_azul_parcela_id.strip()
        grupo = ''
        if cap.categoria_id:
            cat = cap.categoria
            grupo = _rotulo_grupo(cat.grupo or cat.nome)
        mapa[pid] = {
            'valor': cap.valorPago or Decimal('0'),
            'grupo': grupo or 'SEM GRUPO',
            'desc': (cap.descricao or '')[:80],
            'categoria_tipo': getattr(cap.categoria, 'tipo', '') if cap.categoria_id else '',
        }
    return mapa


def conferir_grupos_mes(
    empresa,
    *,
    data_de: date,
    data_ate: date,
    client: ContaAzulClient | None = None,
) -> dict:
    """
    Compara totais por grupo (prefixo do plano) — CA API vs CAP local.
    Retorna linhas, titulos faltantes e totais.
    """
    client = client or ContaAzulClient.para_empresa(empresa)
    ca = _titulos_ca_pagos(empresa, client, data_de, data_ate)
    sf = _titulos_sf_pagos(empresa, data_de, data_ate)

    por_grupo: dict[str, LinhaGrupo] = {}

    def linha(grupo_nome: str) -> LinhaGrupo:
        chave = _prefixo_grupo(grupo_nome)
        rotulo = _rotulo_grupo(grupo_nome)
        if chave not in por_grupo:
            por_grupo[chave] = LinhaGrupo(chave=chave, rotulo=rotulo)
        return por_grupo[chave]

    for pid, info in ca.items():
        lg = linha(info['grupo'])
        lg.total_ca += info['valor']
        if pid not in sf:
            lg.so_ca.append(
                TituloDiff(pid, info['valor'], Decimal('0'), info['desc'], info['grupo']),
            )

    for pid, info in sf.items():
        lg = linha(info['grupo'])
        lg.total_sf += info['valor']
        if pid not in ca:
            lg.so_sf.append(
                TituloDiff(pid, Decimal('0'), info['valor'], info['desc'], info['grupo']),
            )

    for pid in set(ca.keys()) & set(sf.keys()):
        vc, vs = ca[pid]['valor'], sf[pid]['valor']
        if abs(vc - vs) > Decimal('0.01'):
            grupo = ca[pid]['grupo']
            lg = linha(grupo)
            lg.valor_dif.append(
                TituloDiff(pid, vc, vs, ca[pid]['desc'], grupo),
            )

    linhas = sorted(por_grupo.values(), key=lambda g: g.chave)

    total_ca = sum(x['valor'] for x in ca.values())
    total_sf = sum(x['valor'] for x in sf.values())
    faltantes = [
        d for g in linhas for d in g.so_ca
    ]
    so_ca_ids = [d.parcela_id for d in faltantes]
    valor_faltante = sum(d.valor_ca for d in faltantes)
    valor_so_sf = sum(
        d.valor_sf for g in linhas for d in g.so_sf
    )

    return {
        'linhas': linhas,
        'total_ca': total_ca,
        'total_sf': total_sf,
        'diferenca_total': total_ca - total_sf,
        'titulos_so_ca': len(so_ca_ids),
        'valor_so_ca': valor_faltante,
        'titulos_so_sf': sum(len(g.so_sf) for g in linhas),
        'valor_so_sf': valor_so_sf,
        'ids_so_ca': so_ca_ids,
        'data_de': data_de,
        'data_ate': data_ate,
    }