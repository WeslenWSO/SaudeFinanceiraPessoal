"""Rastreia diferença Conta Azul (pagas) × TOTAL SAÍDAS do fluxo no mês."""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import Decimal

from contasapagar.models import ContasaPagar
from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
from dashboard.conta_azul.conferencia_grupos import conferir_grupos_mes
from emprestimos.models import ParcelaEmprestimo
from fluxo_de_caixa.services.montar_fluxo_mensal import _cap_empresa_q, totais_fluxo_mes


def _intervalo(ano: int, mes: int) -> tuple[date, date]:
    de = date(ano, mes, 1)
    ate = date(ano, mes, monthrange(ano, mes)[1])
    return de, ate


def _parcelas_emprestimo_mes(empresa, ano: int, mes: int) -> list[dict]:
    linhas: list[dict] = []
    for p in (
        ParcelaEmprestimo.objects.filter(
            emprestimo__empresa=empresa,
            data_vencimento__year=ano,
            data_vencimento__month=mes,
        )
        .select_related('emprestimo', 'emprestimo__banco')
        .order_by('data_vencimento', 'numero')
    ):
        if p.status not in ('paga', 'quitada') and not (p.valor_pago or 0):
            continue
        v = p.valor_pago if p.valor_pago is not None else (p.valor_parcela or Decimal('0'))
        if v <= 0:
            continue
        emp = p.emprestimo
        linhas.append({
            'parcela_id': p.pk,
            'contrato': emp.numero_contrato,
            'banco': (emp.banco.nome if emp.banco_id else '') or emp.cooperativa or '',
            'data': p.data_vencimento,
            'valor': v,
            'numero': p.numero,
        })
    return linhas


def _caps_fluxo_mes(empresa, de: date, ate: date):
    return (
        ContasaPagar.objects.filter(
            _cap_empresa_q(empresa),
            status='pago',
            dtPag__gte=de,
            dtPag__lte=ate,
            valorPago__gt=0,
            categoria__tipo__in=['D', 'I', 'L', 'E'],
        )
        .select_related('categoria', 'fornecedor')
        .order_by('dtPag', 'id')
    )


def rastrear_dif_ca_fluxo_mes(empresa, ano: int, mes: int) -> dict:
    """
    Explica CA − Fluxo TOTAL SAÍDAS com listas acionáveis.
  - titulos_so_ca: no CA, não importados no SF
  - valor_dif: mesmo id, valores diferentes
  - caps_sem_id_ca: no fluxo, sem vínculo CA
  - caps_com_id_so_sf: com id mas não veio na API do mês
  """
    de, ate = _intervalo(ano, mes)
    fluxo = totais_fluxo_mes(empresa, ano, mes)
    try:
        conf = conferir_grupos_mes(empresa, data_de=de, data_ate=ate)
    except ContaAzulAPIError as exc:
        return {'erro': str(exc), 'ano': ano, 'mes': mes}

    alvo = conf['total_ca'] - fluxo['total_saidas']

    candidatos: list[dict] = []

    for g in conf['linhas']:
        for d in g.so_ca:
            candidatos.append({
                'tipo': 'so_ca',
                'impacto': d.valor_ca,
                'parcela_id': d.parcela_id,
                'grupo': d.grupo or g.rotulo,
                'descricao': d.descricao,
                'valor_ca': d.valor_ca,
                'valor_sf': Decimal('0'),
                'dica': 'Importar/sync despesas ou criar CAP com este parcela_id.',
            })
        for d in g.valor_dif:
            delta = d.valor_ca - d.valor_sf
            candidatos.append({
                'tipo': 'valor_dif',
                'impacto': delta,
                'parcela_id': d.parcela_id,
                'grupo': d.grupo or g.rotulo,
                'descricao': d.descricao,
                'valor_ca': d.valor_ca,
                'valor_sf': d.valor_sf,
                'dica': 'Conferir valorPago no CAP vs liquido na API.',
            })

    caps = list(_caps_fluxo_mes(empresa, de, ate))
    from dashboard.conta_azul.conferencia_grupos import _titulos_ca_pagos, _titulos_sf_pagos

    client = ContaAzulClient.para_empresa(empresa)
    ca_map = _titulos_ca_pagos(empresa, client, de, ate)
    sf_map = _titulos_sf_pagos(empresa, de, ate)

    sem_id: list[dict] = []
    for cap in caps:
        pid = (cap.conta_azul_parcela_id or '').strip()
        if pid:
            continue
        sem_id.append({
            'tipo': 'cap_sem_id_ca',
            'impacto': -(cap.valorPago or Decimal('0')),
            'cap_id': cap.pk,
            'data': cap.dtPag,
            'grupo': (cap.categoria.grupo or cap.categoria.nome) if cap.categoria_id else 'SEM CAT',
            'descricao': (cap.descricao or cap.numdoc or '')[:80],
            'valor': cap.valorPago,
            'dica': 'Entra no fluxo; API CA não amarra por parcela_id.',
        })

    for cap in caps:
        pid = (cap.conta_azul_parcela_id or '').strip()
        if not pid or pid in ca_map:
            continue
        candidatos.append({
            'tipo': 'cap_id_fora_ca',
            'impacto': -(cap.valorPago or Decimal('0')),
            'parcela_id': pid,
            'cap_id': cap.pk,
            'grupo': (cap.categoria.grupo or '') if cap.categoria_id else '',
            'descricao': (cap.descricao or '')[:80],
            'valor_sf': cap.valorPago,
            'dica': 'CAP com ID CA mas título não veio na busca do mês (dtPag x dt pagamento).',
        })

    parcelas = _parcelas_emprestimo_mes(empresa, ano, mes)
    soma_parc = sum(p['valor'] for p in parcelas)

    # CAP tipo E no mês (pode duplicar parcela?)
    emp_caps = sum(
        (c.valorPago or Decimal('0'))
        for c in caps
        if c.categoria_id and c.categoria.tipo == 'E'
    )

    candidatos.sort(key=lambda x: abs(x.get('impacto') or Decimal('0')), reverse=True)

    possiveis_250 = [c for c in candidatos if abs((c.get('impacto') or 0) - alvo) <= Decimal('1.00')]
    proximos = candidatos[:15]

    return {
        'ano': ano,
        'mes': mes,
        'data_de': de,
        'data_ate': ate,
        'fluxo': fluxo,
        'total_ca': conf['total_ca'],
        'total_sf_conferencia': conf['total_sf'],
        'diferenca_conferencia': conf['diferenca_total'],
        'diferenca_alvo': alvo,
        'soma_caps_fluxo': sum(c.valorPago or 0 for c in caps),
        'soma_parcelas': soma_parc,
        'emp_cap_tipo_e': emp_caps,
        'candidatos': candidatos,
        'proximos': proximos,
        'possiveis_fecham_alvo': possiveis_250,
        'parcelas': parcelas,
        'caps_sem_id_ca': sem_id,
        'n_ca_titulos': len(ca_map),
        'n_sf_titulos': len(sf_map),
    }