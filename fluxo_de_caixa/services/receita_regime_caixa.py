"""Receitas no fluxo — regime de caixa (uma contribuição por parcela/mês, sem baixas espelhadas)."""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import Decimal

from django.db.models import Sum

from contasareceber.models import BaixaContaAReceber, ContaAReceber

_STATUS_CAR_FLUXO_RECEITA = frozenset({'pago', 'cartao'})


def _prioridade_car_fluxo(car: ContaAReceber) -> int:
    if car.status == 'pago':
        return 2
    if car.status == 'cartao':
        return 1
    return 0


def car_entra_fluxo_receita(car: ContaAReceber) -> bool:
    return car.status in _STATUS_CAR_FLUXO_RECEITA


def escolher_cars_unicos_por_parcela_ca(cars) -> list[ContaAReceber]:
    """Vários CARs locais para a mesma parcela CA — fica o título ativo (não cancelado)."""
    sem_parcela: list[ContaAReceber] = []
    por_pid: dict[str, ContaAReceber] = {}
    for car in cars:
        if not car_entra_fluxo_receita(car):
            continue
        pid = (car.conta_azul_parcela_id or '').strip()
        if not pid:
            sem_parcela.append(car)
            continue
        atual = por_pid.get(pid)
        if atual is None or _prioridade_car_fluxo(car) > _prioridade_car_fluxo(atual):
            por_pid[pid] = car
        elif (
            _prioridade_car_fluxo(car) == _prioridade_car_fluxo(atual)
            and car.pk < atual.pk
        ):
            por_pid[pid] = car
    return sem_parcela + list(por_pid.values())


def filtrar_baixas_receita_fluxo(baixas) -> list:
    """
    Uma linha por recebimento na listagem: ignora cancelados, baixa duplicada no mesmo CAR
    e título espelhado (mesma parcela CA, data e valor).
    """
    candidatos = [b for b in baixas if car_entra_fluxo_receita(b.conta_a_receber)]

    seen_car: set[tuple] = set()
    por_car: list = []
    for b in sorted(candidatos, key=lambda x: (x.conta_a_receber_id, x.data_recebimento, x.pk)):
        v = (b.valor_recebido or Decimal('0')).quantize(Decimal('0.01'))
        key = (b.conta_a_receber_id, b.data_recebimento, v)
        if key in seen_car:
            continue
        seen_car.add(key)
        por_car.append(b)

    melhor_parcela: dict[tuple, object] = {}
    sem_parcela: list = []
    for b in por_car:
        car = b.conta_a_receber
        pid = (car.conta_azul_parcela_id or '').strip()
        v = (b.valor_recebido or Decimal('0')).quantize(Decimal('0.01'))
        if not pid:
            sem_parcela.append(b)
            continue
        key = (pid, b.data_recebimento, v)
        atual = melhor_parcela.get(key)
        if atual is None or _prioridade_car_fluxo(car) > _prioridade_car_fluxo(atual.conta_a_receber):
            melhor_parcela[key] = b
        elif (
            _prioridade_car_fluxo(car) == _prioridade_car_fluxo(atual.conta_a_receber)
            and car.pk < atual.conta_a_receber.pk
        ):
            melhor_parcela[key] = b

    return sorted(
        sem_parcela + list(melhor_parcela.values()),
        key=lambda x: (x.data_recebimento, x.pk),
    )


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
    if not car_entra_fluxo_receita(car):
        return Decimal('0')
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
    if not car_entra_fluxo_receita(car):
        return Decimal('0')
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


def remover_baixas_cars_cancelados_periodo(
    empresa,
    data_de: date,
    data_ate: date,
    *,
    dry_run: bool = False,
) -> dict:
    """Baixas de títulos cancelados não entram no fluxo — remove do cadastro local."""
    qs = BaixaContaAReceber.objects.filter(
        empresa=empresa,
        conta_a_receber__status='cancelado',
        data_recebimento__gte=data_de,
        data_recebimento__lte=data_ate,
    )
    n = qs.count()
    if n and not dry_run:
        qs.delete()
    return {'removidas': n}