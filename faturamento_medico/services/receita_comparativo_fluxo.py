"""Totais de faturamento médico para comparativo com o fluxo de caixa."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from django.db.models import Q

from faturamento_medico.models import ExtratoPagamentoConvenio, FaturamentoMedico, ItemServico
from faturamento_medico.services.acerto_caixa import _eh_aguardando_faturamento
from faturamento_medico.services.valor_pago_exibicao import valor_pago_para_exibicao


def _normalizar_status(s: str) -> str:
    t = (s or '').strip().lower()
    return (
        t.replace('ê', 'e')
        .replace('é', 'e')
        .replace('á', 'a')
        .replace('ã', 'a')
        .replace('ç', 'c')
    )


def status_agendamento_elegivel_faturamento(status_txt: str | None) -> bool:
    """
    Incluir na soma do comparativo: Concluído/Realizado e Aguardando faturamento
    (mesmas variações usadas no acerto de caixa).
    """
    if not (status_txt or '').strip():
        return False
    if _eh_aguardando_faturamento(status_txt):
        return True
    norm = _normalizar_status(status_txt)
    if 'conclu' in norm or 'realiz' in norm:
        return True
    return False


def q_faturamento_status_agendamento_elegivel():
    """Filtro OR em SQL (aproximação das regras acima)."""
    return (
        Q(status_agendamento__icontains='aguard') & Q(status_agendamento__icontains='fatur')
        | Q(status_agendamento__icontains='conclu')
        | Q(status_agendamento__icontains='realiz')
    )


def valor_item_comparativo_fluxo(item: ItemServico, faturamento: FaturamentoMedico) -> Decimal:
    """Mesma lógica do resumo do acerto: pago ou total se aguardando faturamento."""
    vp = valor_pago_para_exibicao(item)
    if vp is not None and vp > 0:
        return vp
    if _eh_aguardando_faturamento(faturamento.status_agendamento or ''):
        try:
            return Decimal(str(item.total or item.valor or 0))
        except Exception:
            return Decimal('0')
    return Decimal('0')


def _lote_somente_status_elegivel(empresa_id: int, lote_pk: int) -> bool:
    fats = FaturamentoMedico.objects.filter(empresa_id=empresa_id, lote=str(lote_pk))
    if not fats.exists():
        return True
    for st in fats.values_list('status_agendamento', flat=True):
        if not status_agendamento_elegivel_faturamento(st):
            return False
    return True


def totais_faturamento_mensais_caixa(
    empresa,
    ano: int,
) -> dict[str, list[Decimal]]:
    """
    Extrato (data recebimento) + particulares (data fechamento),
    apenas status de agendamento elegível.
    """
    from fluxo_de_caixa.services.montar_fluxo_mensal import _zeros

    extrato = _zeros(12)
    particulares = _zeros(12)

    for ext in ExtratoPagamentoConvenio.objects.filter(
        empresa=empresa,
        data_recebimento__year=ano,
        valor_recebido__gt=0,
    ).select_related('lote_faturamento'):
        if ext.lote_faturamento_id and not _lote_somente_status_elegivel(
            empresa.pk, ext.lote_faturamento_id
        ):
            continue
        if not ext.data_recebimento:
            continue
        extrato[ext.data_recebimento.month - 1] += ext.valor_recebido or Decimal('0')

    itens = (
        ItemServico.objects.filter(
            faturamento__empresa=empresa,
            faturamento__data_fechamento__isnull=False,
            faturamento__data_fechamento__year=ano,
        )
        .select_related('faturamento')
    )
    for item in itens:
        fat = item.faturamento
        if not status_agendamento_elegivel_faturamento(fat.status_agendamento):
            continue
        v = valor_item_comparativo_fluxo(item, fat)
        if v <= 0:
            continue
        particulares[fat.data_fechamento.month - 1] += v

    total = _zeros(12)
    for i in range(12):
        total[i] = extrato[i] + particulares[i]

    return {
        'fat_extrato_convenio': list(extrato),
        'fat_particular_fechamento': list(particulares),
        'fat_total_caixa': list(total),
    }


def mapa_faturamento_por_categoria_ano(empresa, ano: int) -> dict[tuple[int, int], Decimal]:
    """Valores por categoria × mês (convênio casado + particulares rateados)."""
    from categoria.models import Categoria

    from fluxo_de_caixa.services.montar_fluxo_mensal import (
        _mapa_receitas_por_categoria_mes,
        _ordenar_grupos,
    )

    mapa: dict[tuple[int, int], Decimal] = defaultdict(lambda: Decimal('0'))
    cats = list(Categoria.objects.filter(empresa=empresa, tipo='R'))
    mapa_car = _mapa_receitas_por_categoria_mes(empresa, ano)

    for ext in ExtratoPagamentoConvenio.objects.filter(
        empresa=empresa,
        data_recebimento__year=ano,
        valor_recebido__gt=0,
    ):
        if ext.lote_faturamento_id and not _lote_somente_status_elegivel(
            empresa.pk, ext.lote_faturamento_id
        ):
            continue
        if not ext.data_recebimento:
            continue
        mes = ext.data_recebimento.month
        conv = (ext.convenio or '').strip().upper()
        cat_id = None
        for cat in cats:
            nome = (cat.nome or '').upper()
            grupo = (cat.grupo or '').upper()
            if conv and (conv in nome or nome in conv or conv in grupo):
                cat_id = cat.id
                break
        if cat_id:
            mapa[(cat_id, mes)] += ext.valor_recebido or Decimal('0')

    cats_part = [c for c in cats if '3.02' in (c.grupo or '') or 'PARTICULAR' in (c.grupo or '').upper()]
    if not cats_part:
        cats_part = [c for c in cats if 'PARTICULAR' in (c.nome or '').upper()]

    particulares_mes: dict[int, Decimal] = defaultdict(lambda: Decimal('0'))
    for item in ItemServico.objects.filter(
        faturamento__empresa=empresa,
        faturamento__data_fechamento__isnull=False,
        faturamento__data_fechamento__year=ano,
    ).select_related('faturamento'):
        fat = item.faturamento
        if not status_agendamento_elegivel_faturamento(fat.status_agendamento):
            continue
        v = valor_item_comparativo_fluxo(item, fat)
        if v <= 0 or not fat.data_fechamento:
            continue
        particulares_mes[fat.data_fechamento.month] += v

    for mes, total_mes in particulares_mes.items():
        if not cats_part or total_mes <= 0:
            continue
        pesos = [(c.id, mapa_car.get((c.id, mes), Decimal('0'))) for c in cats_part]
        soma_peso = sum(w for _, w in pesos)
        if soma_peso > 0:
            for cid, w in pesos:
                mapa[(cid, mes)] += (total_mes * w / soma_peso).quantize(Decimal('0.01'))
        else:
            parte = (total_mes / len(cats_part)).quantize(Decimal('0.01'))
            for c in cats_part:
                mapa[(c.id, mes)] += parte

    return mapa