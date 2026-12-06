"""Lançamentos que compõem uma célula do fluxo de caixa (categoria × mês)."""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import Decimal

from django.db.models import Count, Q
from django.urls import reverse

from contasapagar.models import ContasaPagar
from contasareceber.models import BaixaContaAReceber, ContaAReceber
from fluxo_de_caixa.services.montar_fluxo_mensal import _cap_empresa_q
from fluxo_de_caixa.services.receita_regime_caixa import filtrar_baixas_receita_fluxo
from dashboard.conta_azul.sync import (
    cancelar_cap_se_ausente_conta_azul,
    remover_cap_da_despesa_transferencia,
)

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


def tipo_categoria_para_bloco(bloco: str) -> str:
    if bloco == 'receita':
        return 'R'
    if bloco == 'estorno':
        return 'T'
    return BLOCO_TIPO_CAP.get(bloco, 'D')


def aplicar_categoria_lancamentos_celula(
    empresa,
    bloco: str,
    selecionados: list[str],
    nova_categoria_id: int,
) -> tuple[int, str | None]:
    """Altera categoria dos lançamentos marcados (CAP ou CAR conforme o bloco)."""
    tipo_esperado = tipo_categoria_para_bloco(bloco)
    from categoria.models import Categoria

    try:
        nova = Categoria.objects.get(id=nova_categoria_id, empresa=empresa, tipo=tipo_esperado)
    except Categoria.DoesNotExist:
        return 0, 'Categoria não encontrada ou incompatível com este bloco.'

    if nova.sintetico == 'S':
        return 0, 'Escolha uma categoria analítica (não sintética).'

    if not selecionados:
        return 0, 'Nenhum lançamento selecionado.'

    cap_ids: list[int] = []
    car_ids: list[int] = []
    for key in selecionados:
        if ':' not in key:
            continue
        kind, raw_id = key.split(':', 1)
        try:
            pk = int(raw_id)
        except ValueError:
            continue
        if kind == 'cap':
            cap_ids.append(pk)
        elif kind in ('car', 'baixa_car'):
            car_ids.append(pk)

    atualizados = 0
    if bloco in ('receita', 'estorno'):
        if cap_ids:
            return 0, 'Seleção inválida para este bloco.'
        if car_ids:
            cars = ContaAReceber.objects.filter(id__in=car_ids, empresa=empresa)
            for car in cars:
                car.categoria = nova
                car.save(update_fields=['categoria'])
                atualizados += 1
    else:
        if car_ids:
            return 0, 'Seleção inválida para este bloco.'
        if cap_ids:
            caps = ContasaPagar.objects.filter(
                id__in=cap_ids,
            ).filter(_cap_empresa_q(empresa))
            for cap in caps:
                cap.categoria = nova
                cap.save(update_fields=['categoria'])
                atualizados += 1

    if atualizados == 0:
        return 0, 'Nenhum lançamento foi atualizado.'
    return atualizados, None


def cancelar_caps_selecionadas_fluxo(
    empresa,
    bloco: str,
    selecionados: list[str],
    *,
    forcar_local: bool = False,
) -> tuple[int, list[str]]:
    """Cancela CAPs marcadas (ausentes no CA ou forçar no SF). Retorna (qtd_ok, mensagens)."""
    if bloco in ('receita', 'estorno'):
        return 0, ['Esta ação vale só para contas a pagar (CAP).']

    cap_ids: list[int] = []
    for key in selecionados:
        if ':' not in key:
            continue
        kind, raw_id = key.split(':', 1)
        if kind != 'cap':
            continue
        try:
            cap_ids.append(int(raw_id))
        except ValueError:
            continue

    if not cap_ids:
        return 0, ['Nenhuma conta a pagar (CAP) selecionada.']

    caps = ContasaPagar.objects.filter(id__in=cap_ids).filter(_cap_empresa_q(empresa))
    msgs: list[str] = []
    ok = 0
    for cap in caps:
        sucesso, msg = cancelar_cap_se_ausente_conta_azul(
            empresa, cap, forcar_local=forcar_local,
        )
        msgs.append(msg)
        if sucesso:
            ok += 1
    return ok, msgs


def _car_ids_de_selecionados(selecionados: list[str]) -> list[int]:
    car_ids: list[int] = []
    for key in selecionados:
        if ':' not in key:
            continue
        kind, raw_id = key.split(':', 1)
        if kind != 'car':
            continue
        try:
            car_ids.append(int(raw_id))
        except ValueError:
            continue
    return car_ids


def excluir_lancamentos_receita_fluxo(
    empresa,
    bloco: str,
    selecionados: list[str],
    *,
    periodo_inicio: date,
    periodo_fim: date,
) -> tuple[int, list[str]]:
    """
    Remove do fluxo: estorna baixas no período ou exclui/cancela CAR sem baixa no período.
    Não altera o Conta Azul.
    """
    if bloco not in ('receita', 'estorno'):
        return 0, ['Esta ação vale só para receitas e estornos (CAR).']

    car_ids = _car_ids_de_selecionados(selecionados)
    if not car_ids:
        return 0, ['Nenhuma conta a receber (CAR) selecionada.']

    di, df = periodo_inicio, periodo_fim
    if di > df:
        di, df = df, di

    from extrato.models import ExtratoMovimento

    cars = ContaAReceber.objects.filter(
        id__in=car_ids,
        empresa=empresa,
    ).prefetch_related('baixas')
    msgs: list[str] = []
    ok = 0

    for car in cars:
        if car.status == 'cartao':
            msgs.append(
                f'CAR #{car.pk} ({car.cliente}): conciliada com cartão — desconcilie antes.',
            )
            continue

        baixas_periodo = [
            b
            for b in car.baixas.all()
            if b.data_recebimento and di <= b.data_recebimento <= df
        ]
        if baixas_periodo:
            for b in baixas_periodo:
                ExtratoMovimento.objects.filter(
                    conta_receber=car,
                    baixa_receber=b,
                ).delete()
                b.delete()
            BaixaContaAReceber.atualizar_totais_na_conta(car)
            ok += 1
            msgs.append(
                f'CAR #{car.pk}: {len(baixas_periodo)} baixa(s) do período removida(s).',
            )
            continue

        no_periodo_sem_baixa = (
            car.status in ('pago', 'cartao')
            and car.data_recebimento
            and di <= car.data_recebimento <= df
            and not car.baixas.exists()
        )
        if no_periodo_sem_baixa:
            from contasareceber.views import _excluir_conta_a_receber_obj

            feito, msg = _excluir_conta_a_receber_obj(
                car,
                empresa.pk,
                permitir_pago=True,
                permitir_cartao=False,
            )
            msgs.append(msg)
            if feito:
                ok += 1
            continue

        msgs.append(
            f'CAR #{car.pk} ({car.cliente}): nenhum recebimento neste período para remover.',
        )

    return ok, msgs


def remover_caps_da_despesa_fluxo(
    empresa,
    bloco: str,
    selecionados: list[str],
) -> tuple[int, list[str]]:
    """Remove CAPs do bloco de despesas (virou transferência ou não é mais despesa no CA)."""
    if bloco in ('receita', 'estorno'):
        return 0, ['Esta ação vale só para contas a pagar (CAP).']

    cap_ids: list[int] = []
    for key in selecionados:
        if ':' not in key:
            continue
        kind, raw_id = key.split(':', 1)
        if kind != 'cap':
            continue
        try:
            cap_ids.append(int(raw_id))
        except ValueError:
            continue

    if not cap_ids:
        return 0, ['Nenhuma conta a pagar (CAP) selecionada.']

    caps = ContasaPagar.objects.filter(id__in=cap_ids).filter(_cap_empresa_q(empresa))
    msgs: list[str] = []
    ok = 0
    for cap in caps:
        remover_cap_da_despesa_transferencia(cap)
        cap.save(update_fields=['status', 'dtPag', 'valorPago', 'obs'])
        ok += 1
        msgs.append(f'CAP #{cap.pk} removida da despesa (transferência / não despesa no CA).')
    return ok, msgs


def _intervalo_mes(ano: int, mes: int) -> tuple[date, date]:
    ultimo = monthrange(ano, mes)[1]
    return date(ano, mes, 1), date(ano, mes, ultimo)


def _label_categoria(categoria) -> str:
    if not categoria:
        return '—'
    return f'{categoria.classificacao} {categoria.nome}'.strip()


def _label_conta_banco(conta) -> str:
    if not conta:
        return '—'
    return str(conta).strip()[:100]


def _label_forma_pagamento_car(car: ContaAReceber) -> str:
    cob = car.get_cobranca_exibicao()
    return (cob or '—')[:80]


def _label_conta_baixa_ou_car(baixa: BaixaContaAReceber | None, car: ContaAReceber) -> str:
    if baixa and baixa.conta_banco_id:
        return _label_conta_banco(baixa.conta_banco)
    return _label_conta_banco(car.conta_banco)


def listar_lancamentos_celula_fluxo(
    empresa,
    ano: int,
    mes: int,
    categoria_id: int,
    bloco: str,
    *,
    periodo_inicio: date | None = None,
    periodo_fim: date | None = None,
    busca_descricao: str | None = None,
) -> dict:
    """
    Retorna linhas detalhadas + total (mesma regra do montar_fluxo_mensal).
    bloco: receita | estorno | despesa | investimento | lucro | emprestimo
    """
    if periodo_inicio and periodo_fim:
        di, df = periodo_inicio, periodo_fim
        if di > df:
            di, df = df, di
    else:
        di, df = _intervalo_mes(ano, mes)
    linhas: list[dict] = []
    termo_busca = (busca_descricao or '').strip()

    if bloco in ('receita', 'estorno'):
        baixas = (
            BaixaContaAReceber.objects.filter(
                empresa=empresa,
                data_recebimento__gte=di,
                data_recebimento__lte=df,
                conta_a_receber__categoria_id=categoria_id,
                conta_a_receber__status__in=['pago', 'cartao'],
            )
            .select_related(
                'conta_banco',
                'conta_banco__banco',
                'conta_a_receber',
                'conta_a_receber__categoria',
                'conta_a_receber__conta_banco',
                'conta_a_receber__conta_banco__banco',
                'conta_a_receber__forma_pagamento',
                'conta_a_receber__nota',
                'conta_a_receber__nota__forma_pagamento',
            )
            .order_by('data_recebimento', 'id')
        )
        if termo_busca:
            baixas = baixas.filter(
                Q(conta_a_receber__cliente__icontains=termo_busca)
                | Q(conta_a_receber__doc__icontains=termo_busca)
            )
        for b in filtrar_baixas_receita_fluxo(baixas):
            car = b.conta_a_receber
            linhas.append({
                'origem': 'Baixa CAR',
                'data': b.data_recebimento,
                'valor': b.valor_recebido or Decimal('0'),
                'descricao': (car.cliente or car.doc or f'CAR #{car.id}')[:120],
                'url': reverse('contasareceber:editar', args=[car.id]),
                'ref': car.doc or '',
                'item_key': f'car:{car.id}',
                'categoria_label': _label_categoria(car.categoria),
                'conta_banco_label': _label_conta_baixa_ou_car(b, car),
                'forma_pagamento_label': _label_forma_pagamento_car(car),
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
            .select_related(
                'conta_banco',
                'conta_banco__banco',
                'categoria',
                'forma_pagamento',
                'nota',
                'nota__forma_pagamento',
            )
            .order_by('data_recebimento', 'id')
        )
        if termo_busca:
            cars = cars.filter(
                Q(cliente__icontains=termo_busca) | Q(doc__icontains=termo_busca)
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
                'item_key': f'car:{car.id}',
                'categoria_label': _label_categoria(car.categoria),
                'conta_banco_label': _label_conta_banco(car.conta_banco),
                'forma_pagamento_label': _label_forma_pagamento_car(car),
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
            .select_related(
                'fornecedor',
                'categoria',
                'conta_banco',
                'conta_banco__banco',
                'cobranca',
            )
            .order_by('dtPag', 'id')
        )
        if termo_busca:
            caps = caps.filter(
                Q(descricao__icontains=termo_busca)
                | Q(numdoc__icontains=termo_busca)
                | Q(fornecedor__razao__icontains=termo_busca)
                | Q(fornecedor__nome_fantasia__icontains=termo_busca)
            )
        for cap in caps:
            forn = ''
            if cap.fornecedor_id:
                forn = (cap.fornecedor.razao or '')[:80]
            desc = (cap.descricao or forn or cap.numdoc or f'CAP #{cap.id}')[:120]
            forma = '—'
            if cap.cobranca_id and cap.cobranca:
                forma = (cap.cobranca.descricao or '—')[:80]
            linhas.append({
                'origem': 'CAP',
                'data': cap.dtPag,
                'valor': cap.valorPago or Decimal('0'),
                'descricao': desc,
                'url': reverse('contasapagar:editar', args=[cap.id]),
                'ref': cap.numdoc or '',
                'item_key': f'cap:{cap.id}',
                'categoria_label': _label_categoria(cap.categoria),
                'conta_banco_label': _label_conta_banco(cap.conta_banco),
                'forma_pagamento_label': forma,
            })

    total = sum((row['valor'] for row in linhas), Decimal('0'))
    return {
        'linhas': linhas,
        'total': total,
        'qtd': len(linhas),
        'data_inicio': di,
        'data_fim': df,
    }