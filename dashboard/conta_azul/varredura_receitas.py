"""Varredura receitas CA × fluxo — reimporta e corrige baixas para fechar diferença."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.core.cache import cache
from django.db.models import Count

from contasareceber.models import BaixaContaAReceber, ContaAReceber
from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
from dashboard.conta_azul.conferencia_receitas import (
    alinhar_baixas_fluxo_car_ca,
    alinhar_valor_baixa_mesmo_mes_com_car,
    conferir_receitas_mes,
)
from django.db.models import Sum

from dashboard.conta_azul.conferencia_receitas import importar_receitas_ca_sem_fluxo_periodo
from dashboard.conta_azul.sync import importar_receitas
from fluxo_de_caixa.services.receita_regime_caixa import (
    deduplicar_baixas_receita_periodo,
    remover_baixas_cars_cancelados_periodo,
)


def contribuicao_fluxo_car_mes(car: ContaAReceber, data_de: date, data_ate: date) -> Decimal:
    """Valor que o título soma no fluxo do mês (mesma regra da planilha)."""
    from fluxo_de_caixa.services.receita_regime_caixa import contribuicao_receita_car_periodo

    return contribuicao_receita_car_periodo(car, data_de, data_ate)


def equalizar_fluxo_tipo_r_com_ca(
    empresa,
    data_de: date,
    data_ate: date,
    ca_titulos: dict[str, dict],
    *,
    dry_run: bool = False,
) -> dict:
    """
    Para cada parcela CA categoria R: garante que o fluxo SF no mês = valor CA.
    Recria baixa única quando não há extrato vinculado.
    """
    stats = {
        'ajustados': 0,
        'sem_car_local': 0,
        'bloqueados_extrato': 0,
        'fora_tipo_r': 0,
        'detalhes': [],
    }
    for pid, info in ca_titulos.items():
        if info.get('categoria_tipo') != 'R':
            stats['fora_tipo_r'] += 1
            continue
        car = ContaAReceber.objects.filter(
            empresa=empresa,
            conta_azul_parcela_id=pid,
        ).first()
        if not car:
            stats['sem_car_local'] += 1
            continue
        v_ca = info['valor']
        atual = contribuicao_fluxo_car_mes(car, data_de, data_ate)
        if abs(atual - v_ca) <= Decimal('0.01'):
            continue
        data_rec = car.data_recebimento
        if not data_rec or not (data_de <= data_rec <= data_ate):
            continue
        baixas = list(car.baixas.prefetch_related('extrato_movimentos').all())
        if any(b.extrato_movimentos.exists() for b in baixas):
            stats['bloqueados_extrato'] += 1
            continue
        stats['detalhes'].append({
            'car_id': car.pk,
            'parcela_id': pid,
            'de': float(atual),
            'para': float(v_ca),
        })
        if dry_run:
            stats['ajustados'] += 1
            continue
        if baixas:
            BaixaContaAReceber.objects.filter(conta_a_receber=car).delete()
        car.valor_recebido = v_ca
        car.data_recebimento = data_rec
        car.status = 'pago'
        car.save(update_fields=['valor_recebido', 'data_recebimento', 'status', 'data_atualizacao'])
        BaixaContaAReceber.objects.create(
            conta_a_receber=car,
            empresa=empresa,
            data_recebimento=data_rec,
            valor_recebido=v_ca,
            desconto=car.desconto or Decimal('0'),
            juros=car.juros or Decimal('0'),
            tarifas=car.tarifas or Decimal('0'),
            tipo_baixa='total',
        )
        stats['ajustados'] += 1
    return stats


def invalidar_cache_ca_recebidos(empresa, data_de: date, data_ate: date) -> None:
    cache.delete(f'ca_recebidos:v2:{empresa.pk}:{data_de}:{data_ate}')
    cache.delete(f'ca_recebidos:{empresa.pk}:{data_de}:{data_ate}')


def reconciliar_baixa_unica_com_car(
    empresa,
    data_de: date,
    data_ate: date,
    *,
    dry_run: bool = False,
) -> dict:
    """Atualiza data/valor da baixa única quando o CAR (pós-CA) diverge mas está no mês."""
    stats = {'ajustados': 0, 'detalhes': []}
    for car in (
        ContaAReceber.objects.filter(
            empresa=empresa,
            conta_azul_parcela_id__gt='',
            status__in=['pago', 'cartao'],
            data_recebimento__gte=data_de,
            data_recebimento__lte=data_ate,
        )
        .exclude(status='cancelado')
        .annotate(n_baixas=Count('baixas'))
        .filter(n_baixas=1)
        .prefetch_related('baixas')
    ):
        b = car.baixas.first()
        if not b:
            continue
        alvo_valor = car.valor_recebido or b.valor_recebido or Decimal('0')
        alvo_data = car.data_recebimento
        if not alvo_data:
            continue
        mudou = (
            b.data_recebimento != alvo_data
            or abs((b.valor_recebido or Decimal('0')) - alvo_valor) > Decimal('0.01')
        )
        if not mudou:
            continue
        stats['detalhes'].append({
            'car_id': car.pk,
            'baixa_id': b.pk,
            'de_data': b.data_recebimento,
            'para_data': alvo_data,
            'valor': alvo_valor,
        })
        if dry_run:
            continue
        b.data_recebimento = alvo_data
        b.valor_recebido = alvo_valor
        b.desconto = car.desconto or Decimal('0')
        b.juros = car.juros or Decimal('0')
        b.tarifas = car.tarifas or Decimal('0')
        b.save(update_fields=[
            'data_recebimento', 'valor_recebido', 'desconto', 'juros', 'tarifas',
            'data_atualizacao',
        ])
        stats['ajustados'] += 1
    return stats


def consolidar_baixas_sem_movimento_extrato(
    empresa,
    data_de: date,
    data_ate: date,
    *,
    dry_run: bool = False,
) -> dict:
    """
    Várias baixas, nenhuma no mês do recebimento CA, soma das baixas = valor do CAR,
    sem vínculo de extrato — vira uma baixa na data do CAR (entra no fluxo do mês).
    """
    stats = {'candidatos': 0, 'consolidados': 0, 'ignorados_extrato': 0, 'detalhes': []}
    for car in (
        ContaAReceber.objects.filter(
            empresa=empresa,
            conta_azul_parcela_id__gt='',
            status__in=['pago', 'cartao'],
            data_recebimento__gte=data_de,
            data_recebimento__lte=data_ate,
        )
        .exclude(status='cancelado')
        .annotate(n_baixas=Count('baixas'))
        .filter(n_baixas__gt=1)
        .prefetch_related('baixas__extrato_movimentos')
    ):
        baixas = list(car.baixas.all())
        soma_mes = sum(
            (b.valor_recebido or Decimal('0'))
            for b in baixas
            if b.data_recebimento and data_de <= b.data_recebimento <= data_ate
        )
        if soma_mes > 0:
            continue
        soma_total = sum((b.valor_recebido or Decimal('0')) for b in baixas)
        alvo = car.valor_recebido or soma_total
        if abs(soma_total - alvo) > Decimal('0.01'):
            continue
        if any(b.extrato_movimentos.exists() for b in baixas):
            stats['ignorados_extrato'] += 1
            continue
        stats['candidatos'] += 1
        stats['detalhes'].append({
            'car_id': car.pk,
            'n_baixas': len(baixas),
            'valor': alvo,
            'data': car.data_recebimento,
        })
        if dry_run:
            continue
        BaixaContaAReceber.objects.filter(conta_a_receber=car).delete()
        BaixaContaAReceber.objects.create(
            conta_a_receber=car,
            empresa=empresa,
            data_recebimento=car.data_recebimento,
            valor_recebido=alvo,
            desconto=car.desconto or Decimal('0'),
            juros=car.juros or Decimal('0'),
            tarifas=car.tarifas or Decimal('0'),
            tipo_baixa='total',
        )
        stats['consolidados'] += 1
    return stats


def aplicar_correcoes_locais_receitas(
    empresa,
    data_de: date,
    data_ate: date,
    *,
    ca_titulos: dict[str, dict] | None = None,
    dry_run: bool = False,
) -> dict:
    out = {
        'cancelados': remover_baixas_cars_cancelados_periodo(
            empresa, data_de, data_ate, dry_run=dry_run,
        ),
        'deduplicar': deduplicar_baixas_receita_periodo(
            empresa, data_de, data_ate, dry_run=dry_run,
        ),
        'alinhar': alinhar_baixas_fluxo_car_ca(empresa, data_de, data_ate, dry_run=dry_run),
        'valor_liquido': alinhar_valor_baixa_mesmo_mes_com_car(
            empresa, data_de, data_ate, dry_run=dry_run
        ),
        'reconciliar': reconciliar_baixa_unica_com_car(
            empresa, data_de, data_ate, dry_run=dry_run
        ),
        'consolidar': consolidar_baixas_sem_movimento_extrato(
            empresa, data_de, data_ate, dry_run=dry_run
        ),
        'equalizar': {'ajustados': 0},
    }
    if ca_titulos:
        out['equalizar'] = equalizar_fluxo_tipo_r_com_ca(
            empresa, data_de, data_ate, ca_titulos, dry_run=dry_run
        )
    return out


def varredura_receitas_mes(
    empresa,
    *,
    data_de: date,
    data_ate: date,
    reimportar_ca: bool = True,
    dry_run: bool = False,
) -> dict:
    """
    Varredura completa: conferência antes/depois, reimportação CA, correções locais.
    """
    antes = None
    if not dry_run:
        try:
            antes = conferir_receitas_mes(empresa, data_de=data_de, data_ate=data_ate)
        except ContaAzulAPIError as exc:
            return {'erro': str(exc), 'antes': None, 'depois': None, 'locais': None, 'import': None}

    import_stats = None
    if reimportar_ca and not dry_run:
        invalidar_cache_ca_recebidos(empresa, data_de, data_ate)
        client = ContaAzulClient.para_empresa(empresa)
        import_stats = importar_receitas(
            empresa,
            client,
            data_de=data_de,
            data_ate=data_ate,
            por_recebimento=True,
            somente_recebidos=True,
        )
        if import_stats.get('erro'):
            return {'erro': import_stats['erro'], 'antes': antes, 'depois': None, 'import': import_stats, 'locais': None}
        invalidar_cache_ca_recebidos(empresa, data_de, data_ate)
        import_faltantes = importar_receitas_ca_sem_fluxo_periodo(
            empresa, client, data_de, data_ate,
        )
        if import_stats is not None:
            import_stats['faltantes'] = import_faltantes

    ca_para_equalizar: dict[str, dict] = {}
    if not dry_run:
        try:
            client = ContaAzulClient.para_empresa(empresa)
            from dashboard.conta_azul.conferencia_receitas import _titulos_ca_recebidos

            ca_para_equalizar = _titulos_ca_recebidos(
                empresa, client, data_de, data_ate, usar_cache=True
            )
        except ContaAzulAPIError:
            ca_para_equalizar = {}

    locais = aplicar_correcoes_locais_receitas(
        empresa,
        data_de,
        data_ate,
        ca_titulos=ca_para_equalizar or None,
        dry_run=dry_run,
    )

    depois = None
    if not dry_run:
        try:
            depois = conferir_receitas_mes(empresa, data_de=data_de, data_ate=data_ate)
        except ContaAzulAPIError as exc:
            return {
                'erro': str(exc),
                'antes': antes,
                'depois': None,
                'import': import_stats,
                'locais': locais,
            }

    dif_antes = (antes or {}).get('dif_ca_fluxo_receita')
    dif_depois = (depois or {}).get('dif_ca_fluxo_receita')
    return {
        'antes': antes,
        'depois': depois,
        'import': import_stats,
        'locais': locais,
        'dif_antes': dif_antes,
        'dif_depois': dif_depois,
        'erro': None,
    }