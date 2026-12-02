"""Comparativo de receitas na grade do fluxo (CAR × faturamento médico)."""

from __future__ import annotations

import re
from decimal import Decimal

from fluxo_de_caixa.services.comparar_receita_mes import _serie_faturamento_caixa
from fluxo_de_caixa.services.montar_fluxo_mensal import (
    _mapa_receitas_por_categoria_mes,
    _ordenar_grupos,
    _serie_categoria,
    _zeros,
)
from categoria.models import Categoria
from faturamento_medico.services.receita_comparativo_fluxo import mapa_faturamento_por_categoria_ano


def _prefixo_grupo(nome: str) -> str:
    t = (nome or '').strip().upper()
    m = re.match(r'^(\d+(?:\.\d+)*)', t.replace('-', ' '))
    return m.group(1) if m else ''


def _serie_grupo_prefixo(mapa: dict, cats: list[Categoria], meses: range, prefixo: str) -> list[Decimal]:
    if not prefixo:
        return _zeros(len(list(meses)))
    ids = {
        c.id
        for c in cats
        if _prefixo_grupo(c.grupo or c.nome) == prefixo or (c.grupo or '').upper().startswith(prefixo)
    }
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
    mapa_fat = mapa_faturamento_por_categoria_ano(empresa, ano) if fonte == 'fat' else mapa_car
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
            if fonte == 'fat' and px == '3.01' and fat_totais:
                vals_ref = list(fat_totais['fat_extrato_convenio'])
            elif fonte == 'fat' and px == '3.02' and fat_totais:
                vals_ref = list(fat_totais['fat_particular_fechamento'])
            elif px in por_grupo_cats:
                vals_ref = _serie_grupo_prefixo(mapa_fat, por_grupo_cats[px], meses, px)
        elif nivel == 'subtotal' and 'RECEITA' in cat_nome.upper():
            if fonte == 'fat' and fat_totais:
                vals_ref = list(fat_totais['fat_total_caixa'])
            else:
                for c in cats:
                    for m in meses:
                        vals_ref[m - 1] += mapa_fat.get((c.id, m), Decimal('0'))

        vals = lin.get('valores') or _zeros(12)
        lin['valores_ref'] = vals_ref
        lin['valores_dif'] = [Decimal(str(vals[i] or 0)) - vals_ref[i] for i in range(12)]
        lin['cmp_fonte'] = fonte
        out.append(lin)

    return out


CMP_LABELS = {
    'car': 'Contas a receber (recebido no mês)',
    'fat': 'Faturamento médico (Concluído / Aguard. faturamento)',
}