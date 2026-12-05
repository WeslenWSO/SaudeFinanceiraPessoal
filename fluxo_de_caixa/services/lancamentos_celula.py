"""Lançamentos que compõem uma célula do fluxo de caixa (categoria × mês)."""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import Decimal

from django.db.models import Count
from django.urls import reverse

from contasapagar.models import ContasaPagar
from contasareceber.models import BaixaContaAReceber, ContaAReceber
from fluxo_de_caixa.services.montar_fluxo_mensal import _cap_empresa_q

BLOCO_TIPO_CAP = {
    'receita': 'R',
    'estorno': 'T',
    'despesa': 'D',
    'investimento': 'I',
    'lucro': 'L',
    'emprestimo': 'E',
}

TIPO_BLOCO = {
    'R': 'receita',
    'T': 'estorno',
    'D': 'despesa',
    'I': 'investimento',
    'L': 'lucro',
    'E': 'emprestimo',
}


def _intervalo_mes(ano: int, mes: int) -> tuple[date, date]:
    ultimo = monthrange(ano, mes)[1]
    return date(ano, mes, 1), date(ano, mes, ultimo)


def listar_lancamentos_celula_fluxo(empresa, ano: int, mes: int, categoria_id: int, bloco: str) -> dict:
    """
    Retorna linhas detalhadas + total (mesma regra do montar_fluxo_mensal).
    bloco: receita | estorno | despesa | investimento | lucro | emprestimo
    """
    di, df = _intervalo_mes(ano, mes)
    linhas: list[dict] = []

    if bloco in ('receita', 'estorno'):
        baixas = (
            BaixaContaAReceber.objects.filter(
                empresa=empresa,
                data_recebimento__gte=di,
                data_recebimento__lte=df,
                conta_a_receber__categoria_id=categoria_id,
            )
            .select_related('conta_a_receber', 'conta_a_receber__categoria')
            .order_by('data_recebimento', 'id')
        )
        for b in baixas:
            car = b.conta_a_receber
            linhas.append({
                'origem': 'Baixa CAR',
                'data': b.data_recebimento,
                'valor': b.valor_recebido or Decimal('0'),
                'descricao': (car.cliente or car.doc or f'CAR #{car.id}')[:120],
                'url': reverse('contasareceber:editar', args=[car.id]),
                'ref': car.doc or '',
            })

        cars = (
            ContaAReceber.objects.filter(
                empresa=empresa,
                categoria_id=categoria_id,
                status__in=['pago', 'cartao'],
                data_recebimento__gte=di,
                data_recebimento__lte=df,
            )
            .exclude(status='cancelado')
            .annotate(n_baixas=Count('baixas'))
            .filter(n_baixas=0)
            .order_by('data_recebimento', 'id')
        )
        for car in cars:
            v = car.valor_recebido if car.valor_recebido is not None else (car.valor_a_receber or Decimal('0'))
            linhas.append({
                'origem': 'CAR',
                'data': car.data_recebimento,
                'valor': v,
                'descricao': (car.cliente or car.doc or f'CAR #{car.id}')[:120],
                'url': reverse('contasareceber:editar', args=[car.id]),
                'ref': car.doc or '',
            })
    else:
        tipo = BLOCO_TIPO_CAP.get(bloco, 'D')
        caps = (
            ContasaPagar.objects.filter(
                _cap_empresa_q(empresa),
                categoria_id=categoria_id,
                categoria__tipo=tipo,
                status='pago',
                dtPag__gte=di,
                dtPag__lte=df,
                valorPago__gt=0,
            )
            .select_related('fornecedor', 'categoria')
            .order_by('dtPag', 'id')
        )
        for cap in caps:
            forn = ''
            if cap.fornecedor_id:
                forn = (cap.fornecedor.razao or '')[:80]
            desc = (cap.descricao or forn or cap.numdoc or f'CAP #{cap.id}')[:120]
            linhas.append({
                'origem': 'CAP',
                'data': cap.dtPag,
                'valor': cap.valorPago or Decimal('0'),
                'descricao': desc,
                'url': reverse('contasapagar:editar', args=[cap.id]),
                'ref': cap.numdoc or '',
            })

    total = sum((row['valor'] for row in linhas), Decimal('0'))
    return {
        'linhas': linhas,
        'total': total,
        'qtd': len(linhas),
        'data_inicio': di,
        'data_fim': df,
    }