"""Conferência Conta Azul × SF — receitas por data de recebimento (regime de caixa)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from django.db.models import Count

from categoria.models import Categoria
from contasareceber.models import BaixaContaAReceber, ContaAReceber
from dashboard.conta_azul.client import ContaAzulClient
from dashboard.conta_azul.conferencia_grupos import (
    LinhaGrupo,
    TituloDiff,
    _grupo_do_item_ca,
    _mapa_categorias_ca,
    _prefixo_grupo,
    _rotulo_grupo,
)
from dashboard.conta_azul.sync import (
    _item_financeiro_pago,
    _params_busca_receitas,
    _valor_pago_item,
)
from fluxo_de_caixa.services.montar_fluxo_mensal import (
    _mapa_receitas_por_categoria_mes,
    _serie_tipo,
    montar_linhas_planilha,
)


def _valor_linha_fluxo_receita(linhas, mes: int) -> Decimal:
    idx = mes - 1
    for lin in linhas:
        if lin.get('categoria') == 'RECEITA' and lin.get('nivel') == 'subtotal':
            return lin['valores'][idx]
    return Decimal('0')


def _titulos_ca_recebidos(
    empresa,
    client: ContaAzulClient,
    data_de: date,
    data_ate: date,
) -> dict[str, dict]:
    """Parcelas recebidas no período (API — filtro data pagamento/recebimento)."""
    cache_cat = _mapa_categorias_ca(empresa)
    params = _params_busca_receitas(data_de, data_ate, por_recebimento=True)
    itens = client.buscar_receitas(**params)
    mapa: dict[str, dict] = {}
    for item in itens:
        pid = str(item.get('id') or item.get('id_parcela') or '').strip()
        if not pid or not _item_financeiro_pago(item):
            continue
        v = _valor_pago_item(item)
        if v <= 0:
            continue
        grupo = _grupo_do_item_ca(empresa, item, cache_cat)
        mapa[pid] = {
            'valor': v,
            'grupo': grupo,
            'desc': (item.get('descricao') or '')[:80],
        }
    return mapa


def _titulos_sf_fluxo_recebidos(empresa, data_de: date, data_ate: date) -> dict[str, dict]:
    """
    Valor que entra no fluxo no mês: baixas com data no período;
    sem baixa local, título pago com data_recebimento no período.
    """
    mapa: dict[str, dict] = {}

    for b in (
        BaixaContaAReceber.objects.filter(
            empresa=empresa,
            data_recebimento__gte=data_de,
            data_recebimento__lte=data_ate,
        )
        .select_related('conta_a_receber', 'conta_a_receber__categoria')
    ):
        car = b.conta_a_receber
        pid = (car.conta_azul_parcela_id or '').strip()
        if not pid:
            continue
        cat = car.categoria
        grupo = _rotulo_grupo(cat.grupo or cat.nome) if cat else 'SEM GRUPO'
        v = b.valor_recebido or Decimal('0')
        if pid in mapa:
            mapa[pid]['valor'] += v
        else:
            mapa[pid] = {
                'valor': v,
                'grupo': grupo,
                'desc': (car.cliente or '')[:80],
                'categoria_tipo': getattr(cat, 'tipo', '') if cat else '',
            }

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
        .filter(n_baixas=0)
        .select_related('categoria')
    ):
        pid = car.conta_azul_parcela_id.strip()
        if pid in mapa:
            continue
        cat = car.categoria
        grupo = _rotulo_grupo(cat.grupo or cat.nome) if cat else 'SEM GRUPO'
        vr = car.valor_recebido if car.valor_recebido else car.valor_a_receber
        mapa[pid] = {
            'valor': vr or Decimal('0'),
            'grupo': grupo,
            'desc': (car.cliente or '')[:80],
            'categoria_tipo': getattr(cat, 'tipo', '') if cat else '',
        }
    return mapa


def _total_fluxo_tipo_r_mes(empresa, ano: int, mes: int) -> Decimal:
    rec_cats = list(Categoria.objects.filter(empresa=empresa, tipo='R'))
    mapa = _mapa_receitas_por_categoria_mes(empresa, ano)
    serie = _serie_tipo(mapa, rec_cats, [mes])
    return serie[0] if serie else Decimal('0')


def listar_cars_baixa_desalinhada_recebimento(
    empresa,
    data_de: date,
    data_ate: date,
) -> list[dict]:
    """
    Título com data_recebimento no período (CA) mas baixa em outro mês —
    não entra no fluxo do mês apesar do CAR atualizado.
    """
    linhas: list[dict] = []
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
        .filter(n_baixas__gt=0)
        .prefetch_related('baixas')
        .select_related('categoria')
    ):
        baixas = list(car.baixas.all())
        soma_mes = sum(
            (b.valor_recebido or Decimal('0'))
            for b in baixas
            if data_de <= b.data_recebimento <= data_ate
        )
        if soma_mes > 0:
            continue
        datas_baixa = sorted({b.data_recebimento for b in baixas if b.data_recebimento})
        linhas.append({
            'car_id': car.pk,
            'parcela_id': car.conta_azul_parcela_id,
            'cliente': (car.cliente or '')[:60],
            'valor_car': car.valor_recebido or car.valor_a_receber or Decimal('0'),
            'data_recebimento_car': car.data_recebimento,
            'datas_baixa': datas_baixa,
            'n_baixas': len(baixas),
            'categoria': (car.categoria.nome if car.categoria_id else '')[:50],
        })
    linhas.sort(key=lambda x: x['valor_car'], reverse=True)
    return linhas


def alinhar_baixas_fluxo_car_ca(
    empresa,
    data_de: date,
    data_ate: date,
    *,
    dry_run: bool = False,
) -> dict:
    """
    Ajusta baixa única para data/valor do CAR (pós-sync CA) quando o título
    está recebido no mês mas a baixa ainda aponta para outro mês.
    """
    stats = {'candidatos': 0, 'ajustados': 0, 'ignorados_multi_baixa': 0, 'detalhes': []}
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
        .filter(n_baixas__gt=0)
        .prefetch_related('baixas')
    ):
        baixas = list(car.baixas.all())
        soma_mes = sum(
            (b.valor_recebido or Decimal('0'))
            for b in baixas
            if data_de <= b.data_recebimento <= data_ate
        )
        if soma_mes > 0:
            continue
        stats['candidatos'] += 1
        if len(baixas) != 1:
            stats['ignorados_multi_baixa'] += 1
            continue
        b = baixas[0]
        novo_valor = car.valor_recebido or b.valor_recebido
        stats['detalhes'].append({
            'car_id': car.pk,
            'parcela_id': car.conta_azul_parcela_id,
            'baixa_id': b.pk,
            'de_data': b.data_recebimento,
            'para_data': car.data_recebimento,
            'valor': novo_valor,
        })
        if dry_run:
            continue
        b.data_recebimento = car.data_recebimento
        if novo_valor is not None:
            b.valor_recebido = novo_valor
        b.save(update_fields=['data_recebimento', 'valor_recebido', 'data_atualizacao'])
        stats['ajustados'] += 1
    return stats


def conferir_receitas_mes(
    empresa,
    *,
    data_de: date,
    data_ate: date,
    client: ContaAzulClient | None = None,
) -> dict:
    """CA (recebidos) × SF (contribuição ao fluxo no mês), por grupo de categoria."""
    client = client or ContaAzulClient.para_empresa(empresa)
    ca = _titulos_ca_recebidos(empresa, client, data_de, data_ate)
    sf = _titulos_sf_fluxo_recebidos(empresa, data_de, data_ate)

    por_grupo: dict[str, LinhaGrupo] = {}

    def linha(grupo_nome: str) -> LinhaGrupo:
        chave = _prefixo_grupo(grupo_nome)
        rotulo = _rotulo_grupo(grupo_nome)
        if chave not in por_grupo:
            por_grupo[chave] = LinhaGrupo(chave=chave, rotulo=rotulo)
        return por_grupo[chave]

    for pid, info in ca.items():
        lg = linha(info['grupo'])
        lg.total_ca += info['valor']
        if pid not in sf:
            lg.so_ca.append(
                TituloDiff(pid, info['valor'], Decimal('0'), info['desc'], info['grupo']),
            )

    for pid, info in sf.items():
        lg = linha(info['grupo'])
        lg.total_sf += info['valor']
        if pid not in ca:
            lg.so_sf.append(
                TituloDiff(pid, Decimal('0'), info['valor'], info['desc'], info['grupo']),
            )

    for pid in set(ca.keys()) & set(sf.keys()):
        vc, vs = ca[pid]['valor'], sf[pid]['valor']
        if abs(vc - vs) > Decimal('0.01'):
            grupo = ca[pid]['grupo']
            lg = linha(grupo)
            lg.valor_dif.append(
                TituloDiff(pid, vc, vs, ca[pid]['desc'], grupo),
            )

    linhas = sorted(por_grupo.values(), key=lambda g: g.chave)
    total_ca = sum(x['valor'] for x in ca.values())
    total_sf = sum(x['valor'] for x in sf.values())

    ano, mes = data_de.year, data_de.month
    linhas_planilha = montar_linhas_planilha(empresa, ano)
    fluxo_receita = _valor_linha_fluxo_receita(linhas_planilha, mes)
    fluxo_tipo_r = _total_fluxo_tipo_r_mes(empresa, ano, mes)

    sf_so_tipo_r = sum(
        info['valor']
        for info in sf.values()
        if info.get('categoria_tipo') == 'R'
    )
    sf_sem_categoria_r = sum(
        info['valor']
        for info in sf.values()
        if info.get('categoria_tipo') not in ('R',)
    )

    baixa_desalinhada = listar_cars_baixa_desalinhada_recebimento(empresa, data_de, data_ate)
    impacto_baixa = sum(r['valor_car'] for r in baixa_desalinhada if r['n_baixas'] == 1)

    return {
        'linhas': linhas,
        'total_ca': total_ca,
        'total_sf': total_sf,
        'diferenca_total': total_ca - total_sf,
        'fluxo_receita_linha': fluxo_receita,
        'fluxo_tipo_r_mapa': fluxo_tipo_r,
        'dif_ca_fluxo_receita': total_ca - fluxo_receita,
        'sf_tipo_r_apenas': sf_so_tipo_r,
        'sf_fora_tipo_r': sf_sem_categoria_r,
        'cars_baixa_desalinhada': baixa_desalinhada,
        'impacto_baixa_unica': impacto_baixa,
        'data_de': data_de,
        'data_ate': data_ate,
    }