"""Compara RECEITA do fluxo × CAR (caixa) × faturamento médico — por mês."""

from __future__ import annotations

from decimal import Decimal

from django.db.models import Count, F, Sum
from django.db.models.functions import Coalesce

from categoria.models import Categoria
from contasareceber.models import BaixaContaAReceber, ContaAReceber
from faturamento_medico.models import ExtratoPagamentoConvenio, ItemServico
from fluxo_de_caixa.services.montar_fluxo_mensal import (
    MESES_CURTO,
    _mapa_receitas_por_categoria_mes,
    _serie_tipo,
    _valores_linha_planilha,
    _zeros,
    montar_linhas_planilha,
)


def _serie_fluxo_receita(empresa, ano: int) -> list[Decimal]:
    linhas = montar_linhas_planilha(empresa, ano)
    vals = _valores_linha_planilha(linhas, 'RECEITA')
    return [Decimal(str(v or 0)) for v in vals]


def _serie_car_regime_caixa(empresa, ano: int) -> list[Decimal]:
    """
    Mesma regra do fluxo (categorias tipo R com baixa / CAR pago),
    mais linha «todos os recebidos» sem exigir categoria (diagnóstico).
    """
    meses = list(range(1, 13))
    rec_cats = list(Categoria.objects.filter(empresa=empresa, tipo='R'))
    mapa = _mapa_receitas_por_categoria_mes(empresa, ano)
    por_fluxo = _serie_tipo(mapa, rec_cats, meses)

    totais = _zeros(12)
    valor_car = Coalesce(F('valor_recebido'), F('valor_a_receber'))
    for row in (
        BaixaContaAReceber.objects.filter(
            empresa=empresa,
            data_recebimento__year=ano,
        )
        .values('data_recebimento__month')
        .annotate(total=Sum('valor_recebido'))
    ):
        totais[row['data_recebimento__month'] - 1] += row['total'] or Decimal('0')

    for row in (
        ContaAReceber.objects.filter(
            empresa=empresa,
            status__in=['pago', 'cartao'],
            data_recebimento__isnull=False,
            data_recebimento__year=ano,
        )
        .exclude(status='cancelado')
        .annotate(n_baixas=Count('baixas'))
        .filter(n_baixas=0)
        .values('data_recebimento__month')
        .annotate(total=Sum(valor_car))
    ):
        totais[row['data_recebimento__month'] - 1] += row['total'] or Decimal('0')

    sem_categoria = _zeros(12)
    for row in (
        BaixaContaAReceber.objects.filter(
            empresa=empresa,
            data_recebimento__year=ano,
            conta_a_receber__categoria__isnull=True,
        )
        .values('data_recebimento__month')
        .annotate(total=Sum('valor_recebido'))
    ):
        sem_categoria[row['data_recebimento__month'] - 1] += row['total'] or Decimal('0')

    return {
        'car_tipo_r_fluxo': list(por_fluxo),
        'car_todos_recebidos': list(totais),
        'car_sem_categoria': list(sem_categoria),
    }


def _serie_faturamento_caixa(empresa, ano: int) -> dict[str, list[Decimal]]:
    """
    Faturamento médico em regime de caixa operacional:
    - Convênios: extrato de pagamento (data_recebimento)
    - Particulares: itens com valor_pago na data_fechamento do faturamento
    """
    extrato = _zeros(12)
    particulares = _zeros(12)

    for row in (
        ExtratoPagamentoConvenio.objects.filter(
            empresa=empresa,
            data_recebimento__year=ano,
            valor_recebido__gt=0,
        )
        .values('data_recebimento__month')
        .annotate(total=Sum('valor_recebido'))
    ):
        extrato[row['data_recebimento__month'] - 1] += row['total'] or Decimal('0')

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
        particulares[row['faturamento__data_fechamento__month'] - 1] += row['total'] or Decimal('0')

    total = _zeros(12)
    for i in range(12):
        total[i] = extrato[i] + particulares[i]

    return {
        'fat_extrato_convenio': list(extrato),
        'fat_particular_fechamento': list(particulares),
        'fat_total_caixa': list(total),
    }


def montar_comparativo_receita(empresa, ano: int) -> dict:
    fluxo = _serie_fluxo_receita(empresa, ano)
    car = _serie_car_regime_caixa(empresa, ano)
    fat = _serie_faturamento_caixa(empresa, ano)

    linhas: list[dict] = []
    for m in range(1, 13):
        idx = m - 1
        fl = fluxo[idx]
        cr = car['car_tipo_r_fluxo'][idx]
        ct = car['car_todos_recebidos'][idx]
        ft = fat['fat_total_caixa'][idx]
        linhas.append({
            'mes': m,
            'mes_rotulo': f'{MESES_CURTO[m - 1]}/{ano}',
            'fluxo_receita': fl,
            'car_fluxo': cr,
            'car_total': ct,
            'car_sem_categoria': car['car_sem_categoria'][idx],
            'dif_fluxo_car': fl - cr,
            'dif_fluxo_car_total': fl - ct,
            'fat_total': ft,
            'fat_extrato': fat['fat_extrato_convenio'][idx],
            'fat_particular': fat['fat_particular_fechamento'][idx],
            'dif_fluxo_fat': fl - ft,
        })

    tot_fluxo = sum(fluxo)
    tot_car = sum(car['car_tipo_r_fluxo'])
    tot_car_all = sum(car['car_todos_recebidos'])
    tot_fat = sum(fat['fat_total_caixa'])

    return {
        'ano': ano,
        'linhas': linhas,
        'totais': {
            'fluxo_receita': tot_fluxo,
            'car_fluxo': tot_car,
            'car_total': tot_car_all,
            'fat_total': tot_fat,
            'dif_fluxo_car': tot_fluxo - tot_car,
            'dif_fluxo_car_total': tot_fluxo - tot_car_all,
            'dif_fluxo_fat': tot_fluxo - tot_fat,
        },
        'legenda': {
            'fluxo': 'Linha RECEITA do fluxo de caixa (Conta Azul / categorias R).',
            'car': 'Contas a receber — recebido no mês (mesma regra do fluxo).',
            'car_total': 'Todo valor baixado no CAR, inclusive sem categoria.',
            'fat': 'Extratos de convênio (data recebimento) + particulares (data fechamento / valor pago).',
        },
    }