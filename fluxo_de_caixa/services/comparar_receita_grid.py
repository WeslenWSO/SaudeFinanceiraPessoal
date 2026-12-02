"""Comparativo de receitas na grade do fluxo (CAR × faturamento médico)."""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal

from django.db.models import Sum

from categoria.models import Categoria
from faturamento_medico.models import ExtratoPagamentoConvenio, ItemServico
from fluxo_de_caixa.services.comparar_receita_mes import _serie_faturamento_caixa
from fluxo_de_caixa.services.montar_fluxo_mensal import (
    _mapa_receitas_por_categoria_mes,
    _ordenar_grupos,
    _serie_categoria,
    _zeros,
)


def _prefixo_grupo(nome: str) -> str:
    t = (nome or '').strip().upper()
    m = re.match(r'^(\d+(?:\.\d+)*)', t.replace('-', ' '))
    return m.group(1) if m else ''


def _mapa_faturamento_por_categoria_mes(empresa, ano: int) -> dict[tuple[int, int], Decimal]:
    """Extrato (convênio → categoria) + particulares (proporção nos itens 3.02 no fluxo)."""
    mapa: dict[tuple[int, int], Decimal] = defaultdict(lambda: Decimal('0'))
    cats = list(Categoria.objects.filter(empresa=empresa, tipo='R'))

    for ext in (
        ExtratoPagamentoConvenio.objects.filter(
            empresa=empresa,
            data_recebimento__year=ano,
            valor_recebido__gt=0,
        )
        .only('convenio', 'data_recebimento', 'valor_recebido')
    ):
        mes = ext.data_recebimento.month if ext.data_recebimento else 0
        if not mes:
            continue
        conv = (ext.convenio or '').strip().upper()
        cat_id = None
        for cat in cats:
            nome = (cat.nome or '').upper()
            grupo = (cat.grupo or '').upper()
            if conv and (conv in nome or nome in conv or conv in grupo):
                cat_id = cat.id
                break
        if not cat_id:
            for cat in cats:
                if (cat.grupo or '').startswith('3.01') or 'CONVÊNIO' in (cat.grupo or '').upper():
                    if conv and conv[:4] in (cat.nome or '').upper():
                        cat_id = cat.id
                        break
        if cat_id:
            mapa[(cat_id, mes)] += ext.valor_recebido or Decimal('0')

  # Particulares: soma mensal distribuída pelas categorias do grupo 3.02 conforme peso no CAR/fluxo
    mapa_car = _mapa_receitas_por_categoria_mes(empresa, ano)
    meses = range(1, 13)
    cats_part = [c for c in cats if '3.02' in (c.grupo or '') or 'PARTICULAR' in (c.grupo or '').upper()]
    if not cats_part:
        cats_part = [c for c in cats if 'PARTICULAR' in (c.nome or '').upper()]

    for row in (
        ItemServico.objects.filter(
            faturamento__empresa=empresa,
            faturamento__data_fechamento__isnull=False,
            faturamento__data_fechamento__year=ano,
            valor_pago__gt=0,
        )
        .values('faturamento__data_fechamento__month')
        .annotate(total=Sum('valor_pago'))
    ):
        mes = row['faturamento__data_fechamento__month']
        total_mes = row['total'] or Decimal('0')
        if not cats_part:
            continue
        pesos = []
        for cat in cats_part:
            w = mapa_car.get((cat.id, mes), Decimal('0'))
            pesos.append((cat.id, w))
        soma_peso = sum(w for _, w in pesos)
        if soma_peso > 0:
            for cid, w in pesos:
                mapa[(cid, mes)] += (total_mes * w / soma_peso).quantize(Decimal('0.01'))
        else:
            parte = (total_mes / len(cats_part)).quantize(Decimal('0.01'))
            for cat in cats_part:
                mapa[(cat.id, mes)] += parte

    return mapa


def _serie_grupo_prefixo(mapa: dict, cats: list[Categoria], meses: range, prefixo: str) -> list[Decimal]:
    if not prefixo:
        return _zeros(len(list(meses)))
    ids = {c.id for c in cats if _prefixo_grupo(c.grupo or c.nome) == prefixo or (c.grupo or '').upper().startswith(prefixo)}
    out = _zeros(len(list(meses)))
    for i, m in enumerate(meses):
        for cid in ids:
            out[i] += mapa.get((cid, m), Decimal('0'))
    return out


def anexar_comparativo_receita_grid(
    linhas: list[dict],
    empresa,
    ano: int,
    fonte: str,
) -> list[dict]:
    """
    fonte: 'car' | 'fat'
    Preenche valores_ref e valores_dif nas linhas bloco=receita.
    """
    if fonte not in ('car', 'fat'):
        return linhas

    meses = range(1, 13)
    cats = list(Categoria.objects.filter(empresa=empresa, tipo='R'))
    mapa_car = _mapa_receitas_por_categoria_mes(empresa, ano)
    mapa_fat = _mapa_faturamento_por_categoria_mes(empresa, ano) if fonte == 'fat' else mapa_car
    fat_totais = _serie_faturamento_caixa(empresa, ano) if fonte == 'fat' else None

    por_grupo_cats: dict[str, list[Categoria]] = {}
    for nome, grupo_cats in _ordenar_grupos(cats):
        px = _prefixo_grupo(nome)
        if px:
            por_grupo_cats[px] = grupo_cats

    out: list[dict] = []
    for lin in linhas:
        lin = dict(lin)
        if lin.get('bloco') != 'receita':
            out.append(lin)
            continue

        vals_ref = _zeros(12)
        nivel = lin.get('nivel')
        cid = lin.get('categoria_id')
        cat_nome = lin.get('categoria') or ''

        if nivel == 'item' and cid:
            vals_ref = _serie_categoria(mapa_fat, cid, meses)
        elif nivel == 'grupo':
            px = _prefixo_grupo(cat_nome)
            gcats = por_grupo_cats.get(px, [])
            if fonte == 'fat' and px == '3.01':
                vals_ref = list(fat_totais['fat_extrato_convenio']) if fat_totais else _zeros(12)
            elif fonte == 'fat' and px == '3.02':
                vals_ref = list(fat_totais['fat_particular_fechamento']) if fat_totais else _zeros(12)
            elif gcats:
                vals_ref = _serie_grupo_prefixo(mapa_fat, gcats, meses, px)
        elif nivel == 'subtotal' and 'RECEITA' in cat_nome.upper():
            for c in cats:
                for m in meses:
                    vals_ref[m - 1] += mapa_fat.get((c.id, m), Decimal('0'))
            if fonte == 'fat' and fat_totais:
                vals_ref = list(fat_totais['fat_total_caixa'])

        vals = lin.get('valores') or _zeros(12)
        lin['valores_ref'] = vals_ref
        lin['valores_dif'] = [
            Decimal(str(vals[i] or 0)) - vals_ref[i] for i in range(12)
        ]
        lin['cmp_fonte'] = fonte
        out.append(lin)

    return out


CMP_LABELS = {
    'car': 'Contas a receber (recebido no mês)',
    'fat': 'Faturamento médico (caixa operacional)',
}