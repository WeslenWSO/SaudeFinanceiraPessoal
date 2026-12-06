"""Receitas no fluxo — regime de caixa (uma contribuição por parcela/mês, sem baixas espelhadas)."""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import Decimal

from django.db.models import Sum

from contasareceber.models import BaixaContaAReceber, ContaAReceber


def filtrar_baixas_receita_fluxo(baixas) -> list:
    """Uma linha por recebimento (CAR + data + valor); elimina espelhamentos na listagem."""
    seen: set[tuple] = set()
    unicas: list = []
    for b in sorted(baixas, key=lambda x: (x.conta_a_receber_id, x.data_recebimento, x.pk)):
        v = (b.valor_recebido or Decimal('0')).quantize(Decimal('0.01'))
        key = (b.conta_a_receber_id, b.data_recebimento, v)
        if key in seen:
            continue
        seen.add(key)
        unicas.append(b)
    return unicas


def _soma_baixas_sem_duplicatas_identicas(baixas) -> Decimal:
    """
    Soma baixas ignorando pares idênticos (mesma data + mesmo valor).
    Evita inflar o fluxo quando há duas linhas de baixa para o mesmo recebimento.
    """
    seen: set[tuple] = set()
    total = Decimal('0')
    for b in sorted(baixas, key=lambda x: (x.data_recebimento, x.pk)):
        v = b.valor_recebido or Decimal('0')
        key = (b.data_recebimento, v.quantize(Decimal('0.01')))
        if key in seen:
            continue
        seen.add(key)
        total += v
    return total


def contribuicao_receita_car_mes(
    car: ContaAReceber,
    ano: int,
    mes: int,
) -> Decimal:
    """Valor que o CAR contribui na categoria/mês (igual à planilha de fluxo)."""
    ultimo = monthrange(ano, mes)[1]
    data_de = date(ano, mes, 1)
    data_ate = date(ano, mes, ultimo)
    baixas = list(
        car.baixas.filter(
            data_recebimento__gte=data_de,
            data_recebimento__lte=data_ate,
        )
    )
    if baixas:
        return _soma_baixas_sem_duplicatas_identicas(baixas)
    if car.status in ('pago', 'cartao') and car.data_recebimento:
        if data_de <= car.data_recebimento <= data_ate:
            return car.valor_recebido or car.valor_a_receber or Decimal('0')
    return Decimal('0')


def contribuicao_receita_car_periodo(
    car: ContaAReceber,
    data_de: date,
    data_ate: date,
) -> Decimal:
    """Mesma regra da planilha, para um intervalo arbitrário (conferência/varredura)."""
    baixas = list(
        car.baixas.filter(
            data_recebimento__gte=data_de,
            data_recebimento__lte=data_ate,
        )
    )
    if baixas:
        return _soma_baixas_sem_duplicatas_identicas(baixas)
    if car.status in ('pago', 'cartao') and car.data_recebimento:
        if data_de <= car.data_recebimento <= data_ate:
            return car.valor_recebido or car.valor_a_receber or Decimal('0')
    return Decimal('0')


def deduplicar_baixas_receita_periodo(
    empresa,
    data_de: date,
    data_ate: date,
    *,
    dry_run: bool = False,
) -> dict:
    """
    Remove baixas duplicadas (mesma CAR, data e valor).
    Mantém a que tem extrato vinculado; senão a de menor id.
    """
    from django.db.models import Count

    stats = {'cars_afetados': 0, 'removidas': 0, 'detalhes': []}
    qs = (
        ContaAReceber.objects.filter(empresa=empresa)
        .annotate(n_baixas=Count('baixas'))
        .filter(n_baixas__gt=1)
        .prefetch_related('baixas__extrato_movimentos')
    )
    for car in qs:
        todas = list(car.baixas.all())
        if len(todas) < 2:
            continue
        grupos: dict[tuple, list] = {}
        for b in todas:
            if not b.data_recebimento:
                continue
            v = b.valor_recebido or Decimal('0')
            key = (b.data_recebimento, v.quantize(Decimal('0.01')))
            grupos.setdefault(key, []).append(b)
        remover: list[BaixaContaAReceber] = []
        for key, grupo in grupos.items():
            if len(grupo) < 2:
                continue
            com_extrato = [b for b in grupo if b.extrato_movimentos.exists()]
            if com_extrato:
                manter = min(com_extrato, key=lambda x: x.pk)
            else:
                manter = min(grupo, key=lambda x: x.pk)
            for b in grupo:
                if b.pk != manter.pk:
                    remover.append(b)
        if not remover:
            continue
        stats['cars_afetados'] += 1
        stats['detalhes'].append({
            'car_id': car.pk,
            'cliente': (car.cliente or '')[:40],
            'n_remover': len(remover),
        })
        if dry_run:
            stats['removidas'] += len(remover)
            continue
        BaixaContaAReceber.objects.filter(pk__in=[b.pk for b in remover]).delete()
        BaixaContaAReceber.atualizar_totais_na_conta(car)
        stats['removidas'] += len(remover)
    return stats