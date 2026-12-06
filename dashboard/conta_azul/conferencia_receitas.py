"""Conferência Conta Azul × SF — receitas por data de recebimento (regime de caixa)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from django.db.models import Count, Q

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
    _data_recebimento_item,
    _item_financeiro_pago,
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


def _categoria_nome_item_ca(empresa, item: dict, cache_cat: dict) -> str:
    ca_id = ''
    cats = item.get('categorias') or []
    if cats and isinstance(cats[0], dict):
        ca_id = str(cats[0].get('id') or '').strip().lower()
    if not ca_id:
        ca_id = str(item.get('id_categoria') or item.get('categoria_id') or '').strip().lower()
    cat = cache_cat.get(ca_id) if ca_id else None
    if cat:
        return (cat.nome or '').strip().upper()
    if cats and isinstance(cats[0], dict):
        nome = str(cats[0].get('nome') or cats[0].get('descricao') or '').strip()
        if nome:
            return nome.upper()
    return 'SEM CATEGORIA'


def _categorias_grupo_prefixo(empresa, prefixo: str) -> list[Categoria]:
    p = (prefixo or '').strip()
    return [
        c
        for c in Categoria.objects.filter(empresa=empresa, tipo='R')
        if _prefixo_grupo(c.grupo or c.nome) == p
        or (c.grupo or '').upper().startswith(p.upper())
    ]


_CACHE_CA_RECEBIDOS_SEC = 300
_LIMITE_DETALHE_CONFERENCIA_CA = 100


def _titulos_sf_fluxo_recebidos_categoria(
    empresa,
    data_de: date,
    data_ate: date,
    categoria: Categoria,
) -> dict[str, dict]:
    """Contribuição no fluxo no período só dos CAR desta categoria."""
    from fluxo_de_caixa.services.receita_regime_caixa import contribuicao_receita_car_periodo

    mapa: dict[str, dict] = {}
    ids_com_baixa = BaixaContaAReceber.objects.filter(
        empresa=empresa,
        data_recebimento__gte=data_de,
        data_recebimento__lte=data_ate,
    ).values_list('conta_a_receber_id', flat=True)

    cars = (
        ContaAReceber.objects.filter(
            empresa=empresa,
            categoria=categoria,
            conta_azul_parcela_id__gt='',
        )
        .exclude(status='cancelado')
        .filter(
            Q(pk__in=ids_com_baixa)
            | Q(
                status__in=['pago', 'cartao'],
                data_recebimento__gte=data_de,
                data_recebimento__lte=data_ate,
            )
        )
        .distinct()
        .prefetch_related('baixas')
    )
    for car in cars:
        pid = (car.conta_azul_parcela_id or '').strip()
        if not pid:
            continue
        v = contribuicao_receita_car_periodo(car, data_de, data_ate)
        if v <= 0:
            continue
        if pid in mapa:
            mapa[pid]['valor'] += v
        else:
            mapa[pid] = {
                'valor': v,
                'desc': (car.cliente or '')[:80],
            }
    return mapa


def _titulos_ca_recebidos(
    empresa,
    client: ContaAzulClient,
    data_de: date,
    data_ate: date,
    *,
    usar_cache: bool = True,
    enriquecer_detalhe_todos: bool = False,
) -> dict[str, dict]:
    """Parcelas recebidas no período (API — filtro data pagamento/recebimento)."""
    from django.core.cache import cache

    cache_key = f'ca_recebidos:v2:{empresa.pk}:{data_de}:{data_ate}'
    if usar_cache:
        em_cache = cache.get(cache_key)
        if em_cache is not None:
            return em_cache

    from dashboard.conta_azul.sync import (
        _enriquecer_item_receita,
        _precisa_detalhe_parcela_data_pagamento,
        _precisa_detalhe_parcela_recebimento_antecipado,
        buscar_receitas_recebidas_periodo,
    )

    cache_cat = _mapa_categorias_ca(empresa)
    itens = buscar_receitas_recebidas_periodo(client, data_de, data_ate)
    cache_parcelas: dict[str, dict] = {}
    detalhes_buscados = 0
    limite_detalhe = len(itens) if enriquecer_detalhe_todos else _LIMITE_DETALHE_CONFERENCIA_CA
    mapa: dict[str, dict] = {}
    for item in itens:
        pid = str(item.get('id') or item.get('id_parcela') or '').strip()
        if not pid or not _item_financeiro_pago(item):
            continue
        if detalhes_buscados < limite_detalhe and (
            _precisa_detalhe_parcela_data_pagamento(item)
            or _precisa_detalhe_parcela_recebimento_antecipado(item, data_de, data_ate)
        ):
            item = _enriquecer_item_receita(client, item, cache_parcelas)
            detalhes_buscados += 1
        v = _valor_pago_item(item)
        if v <= 0:
            continue
        data_pg = _data_recebimento_item(item)
        if data_pg is not None and not (data_de <= data_pg <= data_ate):
            continue
        grupo = _grupo_do_item_ca(empresa, item, cache_cat)
        cat_nome = _categoria_nome_item_ca(empresa, item, cache_cat)
        cat_obj = None
        cats = item.get('categorias') or []
        ca_id = ''
        if cats and isinstance(cats[0], dict):
            ca_id = str(cats[0].get('id') or '').strip().lower()
        if ca_id:
            cat_obj = cache_cat.get(ca_id)
        mapa[pid] = {
            'valor': v,
            'grupo': grupo,
            'categoria_nome': cat_nome,
            'categoria_tipo': getattr(cat_obj, 'tipo', '') if cat_obj else '',
            'ca_categoria_id': ca_id,
            'desc': (item.get('descricao') or '')[:80],
            'data_recebimento': data_pg,
        }
    if usar_cache:
        cache.set(cache_key, mapa, timeout=_CACHE_CA_RECEBIDOS_SEC)
    return mapa


def _titulos_sf_fluxo_recebidos(empresa, data_de: date, data_ate: date) -> dict[str, dict]:
    """
    Valor que entra no fluxo no mês (mesma regra da planilha — sem somar baixa duplicada).
    """
    from fluxo_de_caixa.services.receita_regime_caixa import contribuicao_receita_car_periodo

    mapa: dict[str, dict] = {}

    ids_com_baixa = BaixaContaAReceber.objects.filter(
        empresa=empresa,
        data_recebimento__gte=data_de,
        data_recebimento__lte=data_ate,
    ).values_list('conta_a_receber_id', flat=True)

    cars = (
        ContaAReceber.objects.filter(
            empresa=empresa,
            conta_azul_parcela_id__gt='',
        )
        .exclude(status='cancelado')
        .filter(
            Q(pk__in=ids_com_baixa)
            | Q(
                status__in=['pago', 'cartao'],
                data_recebimento__gte=data_de,
                data_recebimento__lte=data_ate,
            )
        )
        .distinct()
        .prefetch_related('baixas')
        .select_related('categoria')
    )

    for car in cars:
        pid = (car.conta_azul_parcela_id or '').strip()
        if not pid:
            continue
        v = contribuicao_receita_car_periodo(car, data_de, data_ate)
        if v <= 0:
            continue
        cat = car.categoria
        grupo = _rotulo_grupo(cat.grupo or cat.nome) if cat else 'SEM GRUPO'
        if pid in mapa:
            mapa[pid]['valor'] += v
        else:
            mapa[pid] = {
                'valor': v,
                'grupo': grupo,
                'desc': (car.cliente or '')[:80],
                'categoria_tipo': getattr(cat, 'tipo', '') if cat else '',
                'categoria_nome': (cat.nome or '').strip().upper() if cat else 'SEM CATEGORIA',
            }
    return mapa


@dataclass
class LinhaCategoriaConvenio:
    chave: str
    rotulo: str
    total_ca: Decimal = Decimal('0')
    total_sf: Decimal = Decimal('0')
    total_fluxo: Decimal = Decimal('0')
    titulos_so_ca: list[TituloDiff] = field(default_factory=list)
    titulos_so_sf: list[TituloDiff] = field(default_factory=list)
    valor_dif: list[TituloDiff] = field(default_factory=list)

    @property
    def diferenca_ca_sf(self) -> Decimal:
        return self.total_ca - self.total_sf

    @property
    def diferenca_ca_fluxo(self) -> Decimal:
        return self.total_ca - self.total_fluxo


def conferir_convenios_grupo_mes(
    empresa,
    *,
    data_de: date,
    data_ate: date,
    grupo_prefixo: str = '3.01',
    client: ContaAzulClient | None = None,
    ca_titulos: dict[str, dict] | None = None,
) -> dict:
    """
    Compara cada categoria folha do grupo (ex.: 3.01 convênios):
    API CA × parcelas SF (fluxo) × totais da planilha por categoria.
    """
    mes, ano = data_de.month, data_de.year
    if ca_titulos is None:
        client = client or ContaAzulClient.para_empresa(empresa)
        ca = _titulos_ca_recebidos(empresa, client, data_de, data_ate)
    else:
        ca = ca_titulos
    sf = _titulos_sf_fluxo_recebidos(empresa, data_de, data_ate)

    prefixo = grupo_prefixo.strip()
    px_up = prefixo.upper()

    def no_grupo(grupo_nome: str) -> bool:
        g = (grupo_nome or '').upper()
        return g.startswith(px_up) or _prefixo_grupo(grupo_nome) == prefixo

    cats_grupo = _categorias_grupo_prefixo(empresa, prefixo)
    mapa_fluxo = _mapa_receitas_por_categoria_mes(empresa, ano)
    chave_por_cat_id = {c.id: (c.nome or '').strip().upper() for c in cats_grupo}

    por_cat: dict[str, LinhaCategoriaConvenio] = {}

    def linha_cat(nome: str) -> LinhaCategoriaConvenio:
        chave = (nome or 'SEM CATEGORIA').strip().upper()
        if chave not in por_cat:
            por_cat[chave] = LinhaCategoriaConvenio(chave=chave, rotulo=chave.title())
        return por_cat[chave]

    for c in cats_grupo:
        lg = linha_cat(c.nome or '')
        lg.total_fluxo = mapa_fluxo.get((c.id, mes), Decimal('0'))

    for pid, info in ca.items():
        if not no_grupo(info['grupo']):
            cn = info.get('categoria_nome') or ''
            if cn not in chave_por_cat_id.values():
                continue
        lg = linha_cat(info.get('categoria_nome') or info['grupo'])
        lg.total_ca += info['valor']
        if pid not in sf:
            lg.titulos_so_ca.append(
                TituloDiff(pid, info['valor'], Decimal('0'), info['desc'], info['grupo']),
            )

    for pid, info in sf.items():
        if info.get('categoria_tipo') != 'R':
            continue
        if not no_grupo(info['grupo']) and info.get('categoria_nome') not in chave_por_cat_id.values():
            continue
        lg = linha_cat(info.get('categoria_nome') or info['grupo'])
        lg.total_sf += info['valor']
        if pid not in ca:
            lg.titulos_so_sf.append(
                TituloDiff(pid, Decimal('0'), info['valor'], info['desc'], info['grupo']),
            )

    for pid in set(ca.keys()) & set(sf.keys()):
        ic, isf = ca[pid], sf[pid]
        if not no_grupo(ic['grupo']) and isf.get('categoria_nome') not in chave_por_cat_id.values():
            continue
        vc, vs = ic['valor'], isf['valor']
        if abs(vc - vs) > Decimal('0.01'):
            lg = linha_cat(isf.get('categoria_nome') or ic.get('categoria_nome') or ic['grupo'])
            lg.valor_dif.append(
                TituloDiff(pid, vc, vs, ic['desc'], ic['grupo']),
            )

    linhas = sorted(por_cat.values(), key=lambda x: x.chave)
    total_ca = sum(l.total_ca for l in linhas)
    total_sf = sum(l.total_sf for l in linhas)
    total_fluxo = sum(l.total_fluxo for l in linhas)
    com_dif = [l for l in linhas if abs(l.diferenca_ca_fluxo) > Decimal('0.01')]

    return {
        'grupo_prefixo': prefixo,
        'linhas': linhas,
        'total_ca': total_ca,
        'total_sf': total_sf,
        'total_fluxo': total_fluxo,
        'diferenca_ca_fluxo': total_ca - total_fluxo,
        'com_diferenca': sorted(com_dif, key=lambda x: abs(x.diferenca_ca_fluxo), reverse=True),
        'data_de': data_de,
        'data_ate': data_ate,
    }


def _total_fluxo_tipo_r_mes(empresa, ano: int, mes: int) -> Decimal:
    rec_cats = list(Categoria.objects.filter(empresa=empresa, tipo='R'))
    mapa = _mapa_receitas_por_categoria_mes(empresa, ano)
    serie = _serie_tipo(mapa, rec_cats, [mes])
    return serie[0] if serie else Decimal('0')


def listar_ca_sem_contribuicao_fluxo_mes(
    empresa,
    data_de: date,
    data_ate: date,
    ca: dict[str, dict],
    sf: dict[str, dict],
) -> list[dict]:
    """
    Títulos recebidos no CA no período (tipo R) que não entram no fluxo SF do mês.
    Se existir CAR local, informa datas no SF (CAR e baixas).
    """
    pids = [
        pid
        for pid, info in ca.items()
        if info.get('categoria_tipo') == 'R' and pid not in sf
    ]
    if not pids:
        return []

    cars = {
        (c.conta_azul_parcela_id or '').strip(): c
        for c in ContaAReceber.objects.filter(
            empresa=empresa,
            conta_azul_parcela_id__in=pids,
        )
        .exclude(status='cancelado')
        .select_related('categoria')
        .prefetch_related('baixas')
    }

    linhas: list[dict] = []
    for pid in pids:
        info = ca[pid]
        car = cars.get(pid)
        data_ca = info.get('data_recebimento')
        situacao = 'Não importado no SF'
        data_sf_car = None
        datas_baixa_sf: list[date] = []
        car_id = None

        if car:
            car_id = car.pk
            data_sf_car = car.data_recebimento
            baixas = list(car.baixas.all())
            datas_baixa_sf = sorted(
                {b.data_recebimento for b in baixas if b.data_recebimento}
            )
            soma_mes = sum(
                (b.valor_recebido or Decimal('0'))
                for b in baixas
                if b.data_recebimento and data_de <= b.data_recebimento <= data_ate
            )
            if not baixas:
                situacao = 'CAR no SF, sem baixa'
            elif soma_mes <= 0:
                situacao = 'CAR no SF, baixa em outro mês'
            else:
                situacao = 'CAR no SF, não entrou no mapa do fluxo'

        linhas.append({
            'parcela_id': pid,
            'valor_ca': info['valor'],
            'descricao': info.get('desc') or '',
            'grupo': info.get('grupo') or '',
            'categoria_nome': info.get('categoria_nome') or '',
            'data_ca': data_ca,
            'situacao_sf': situacao,
            'car_id': car_id,
            'data_sf_car': data_sf_car,
            'datas_baixa_sf': datas_baixa_sf,
        })

    linhas.sort(
        key=lambda r: (
            r['data_ca'] or date.min,
            -r['valor_ca'],
        ),
        reverse=True,
    )
    acum = Decimal('0')
    for row in linhas:
        acum += row['valor_ca']
        row['total_acumulado'] = acum
    return linhas


def _titulo_ca_na_categoria_sf(info: dict, categoria: Categoria) -> bool:
    ca_id_sf = (categoria.conta_azul_id or '').strip().lower()
    if ca_id_sf:
        return (info.get('ca_categoria_id') or '').lower() == ca_id_sf
    nome_sf = (categoria.nome or '').strip().upper()
    return (info.get('categoria_nome') or '').upper() == nome_sf


def listar_parcelas_ca_faltantes_categoria(
    empresa,
    client: ContaAzulClient,
    data_de: date,
    data_ate: date,
    categoria: Categoria,
    *,
    usar_cache: bool = False,
    enriquecer_detalhe_todos: bool = True,
) -> list[dict]:
    """Parcelas recebidas no CA (tipo R) na categoria que não entram no fluxo SF no período."""
    ca = _titulos_ca_recebidos(
        empresa,
        client,
        data_de,
        data_ate,
        usar_cache=usar_cache,
        enriquecer_detalhe_todos=enriquecer_detalhe_todos,
    )
    sf = _titulos_sf_fluxo_recebidos_categoria(empresa, data_de, data_ate, categoria)
    faltantes: list[dict] = []
    for pid, info in ca.items():
        if info.get('categoria_tipo') != 'R':
            continue
        if not _titulo_ca_na_categoria_sf(info, categoria):
            continue
        v_ca = info['valor']
        v_sf = sf.get(pid, {}).get('valor', Decimal('0'))
        if abs(v_ca - v_sf) <= Decimal('0.01'):
            continue
        faltantes.append({
            'parcela_id': pid,
            'valor_ca': v_ca,
            'valor_sf': v_sf,
            'diff': v_ca - v_sf,
            'descricao': info.get('desc') or '',
            'data_ca': info.get('data_recebimento'),
        })
    faltantes.sort(key=lambda r: (r['data_ca'] or date.min, -r['valor_ca']), reverse=True)
    return faltantes


def comparar_ca_sf_categoria_periodo(
    empresa,
    client: ContaAzulClient,
    data_de: date,
    data_ate: date,
    categoria: Categoria,
    *,
    usar_cache: bool = False,
    enriquecer_detalhe_todos: bool = True,
) -> dict:
    """Totais e lista do que falta no SF vs CA nesta categoria (data recebimento)."""
    ca = _titulos_ca_recebidos(
        empresa,
        client,
        data_de,
        data_ate,
        usar_cache=usar_cache,
        enriquecer_detalhe_todos=enriquecer_detalhe_todos,
    )
    sf = _titulos_sf_fluxo_recebidos_categoria(empresa, data_de, data_ate, categoria)
    total_ca = Decimal('0')
    faltantes: list[dict] = []
    for pid, info in ca.items():
        if info.get('categoria_tipo') != 'R':
            continue
        if not _titulo_ca_na_categoria_sf(info, categoria):
            continue
        v_ca = info['valor']
        total_ca += v_ca
        v_sf = sf.get(pid, {}).get('valor', Decimal('0'))
        if abs(v_ca - v_sf) > Decimal('0.01'):
            faltantes.append({
                'parcela_id': pid,
                'valor_ca': v_ca,
                'valor_sf': v_sf,
                'diff': v_ca - v_sf,
                'descricao': info.get('desc') or '',
                'data_ca': info.get('data_recebimento'),
            })
    faltantes.sort(key=lambda r: (r['data_ca'] or date.min, -r['valor_ca']), reverse=True)
    total_sf = sum((r['valor'] for r in sf.values()), Decimal('0'))
    return {
        'total_ca': total_ca,
        'total_sf': total_sf,
        'diferenca': total_ca - total_sf,
        'n_faltantes': len(faltantes),
        'faltantes': faltantes,
        'diff_faltantes': sum((r['valor_ca'] - r['valor_sf'] for r in faltantes), Decimal('0')),
    }


def sincronizar_receitas_faltantes_categoria(
    empresa,
    client: ContaAzulClient,
    data_de: date,
    data_ate: date,
    categoria: Categoria,
) -> dict:
    """
    Reimporta recebimentos do período, importa parcelas faltantes da categoria e corrige baixas.
    """
    from dashboard.conta_azul.sync import importar_parcelas_receita_por_ids, importar_receitas
    from dashboard.conta_azul.varredura_receitas import (
        aplicar_correcoes_locais_receitas,
        invalidar_cache_ca_recebidos,
    )

    invalidar_cache_ca_recebidos(empresa, data_de, data_ate)
    antes = comparar_ca_sf_categoria_periodo(
        empresa, client, data_de, data_ate, categoria, usar_cache=False,
    )
    sync_stats = importar_receitas(
        empresa,
        client,
        data_de=data_de,
        data_ate=data_ate,
        por_recebimento=True,
        somente_recebidos=True,
    )
    invalidar_cache_ca_recebidos(empresa, data_de, data_ate)
    meio = comparar_ca_sf_categoria_periodo(
        empresa, client, data_de, data_ate, categoria, usar_cache=False,
    )
    pids = [r['parcela_id'] for r in meio['faltantes'] if r.get('parcela_id')]
    import_pids = (
        importar_parcelas_receita_por_ids(
            empresa, client, pids, data_de=data_de, data_ate=data_ate,
        )
        if pids
        else {}
    )
    invalidar_cache_ca_recebidos(empresa, data_de, data_ate)
    ca_titulos = _titulos_ca_recebidos(
        empresa, client, data_de, data_ate, usar_cache=False, enriquecer_detalhe_todos=False,
    )
    locais = aplicar_correcoes_locais_receitas(
        empresa, data_de, data_ate, ca_titulos=ca_titulos or None,
    )
    depois = comparar_ca_sf_categoria_periodo(
        empresa, client, data_de, data_ate, categoria, usar_cache=False,
    )
    return {
        'antes': antes,
        'meio': meio,
        'depois': depois,
        'import_periodo': sync_stats,
        'import_parcelas': import_pids,
        'locais': locais,
        'pids': pids,
    }


def importar_receitas_ca_sem_fluxo_periodo(
    empresa,
    client: ContaAzulClient,
    data_de: date,
    data_ate: date,
) -> dict:
    """Importa pelo detalhe da parcela os títulos que o CA considera recebidos mas o SF não."""
    from dashboard.conta_azul.sync import importar_parcelas_receita_por_ids
    from dashboard.conta_azul.varredura_receitas import invalidar_cache_ca_recebidos

    invalidar_cache_ca_recebidos(empresa, data_de, data_ate)
    ca = _titulos_ca_recebidos(empresa, client, data_de, data_ate, usar_cache=False)
    sf = _titulos_sf_fluxo_recebidos(empresa, data_de, data_ate)
    linhas = listar_ca_sem_contribuicao_fluxo_mes(empresa, data_de, data_ate, ca, sf)
    pids = [r['parcela_id'] for r in linhas if r.get('parcela_id')]
    if not pids:
        return {'criados': 0, 'atualizados': 0, 'parcelas': 0, 'erros': 0}
    stats = importar_parcelas_receita_por_ids(
        empresa, client, pids, data_de=data_de, data_ate=data_ate,
    )
    stats['parcelas'] = len(pids)
    invalidar_cache_ca_recebidos(empresa, data_de, data_ate)
    return stats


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
        b.desconto = car.desconto or Decimal('0')
        b.juros = car.juros or Decimal('0')
        b.tarifas = car.tarifas or Decimal('0')
        b.save(update_fields=[
            'data_recebimento', 'valor_recebido', 'desconto', 'juros', 'tarifas',
            'data_atualizacao',
        ])
        stats['ajustados'] += 1
    return stats


def alinhar_valor_baixa_mesmo_mes_com_car(
    empresa,
    data_de: date,
    data_ate: date,
    *,
    dry_run: bool = False,
) -> dict:
    """Baixa já no mês correto, mas valor bruto (sem tarifa) — alinha ao Total Recebido do CAR."""
    stats = {'ajustados': 0, 'ignorados_extrato': 0, 'detalhes': []}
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
        .prefetch_related('baixas__extrato_movimentos')
    ):
        alvo = car.valor_recebido
        if alvo is None:
            continue
        b = car.baixas.first()
        if not b or not (data_de <= b.data_recebimento <= data_ate):
            continue
        if b.extrato_movimentos.exists():
            stats['ignorados_extrato'] += 1
            continue
        if abs((b.valor_recebido or Decimal('0')) - alvo) <= Decimal('0.01'):
            continue
        stats['detalhes'].append({
            'car_id': car.pk,
            'baixa_id': b.pk,
            'de': float(b.valor_recebido or 0),
            'para': float(alvo),
        })
        if dry_run:
            stats['ajustados'] += 1
            continue
        b.valor_recebido = alvo
        b.desconto = car.desconto or Decimal('0')
        b.juros = car.juros or Decimal('0')
        b.tarifas = car.tarifas or Decimal('0')
        b.save(update_fields=['valor_recebido', 'desconto', 'juros', 'tarifas', 'data_atualizacao'])
        stats['ajustados'] += 1
    return stats


def conferir_receitas_mes(
    empresa,
    *,
    data_de: date,
    data_ate: date,
    client: ContaAzulClient | None = None,
    ca_titulos: dict[str, dict] | None = None,
    erro_ca: str | None = None,
) -> dict:
    """CA (recebidos) × SF (contribuição ao fluxo no mês), por grupo de categoria."""
    from dashboard.conta_azul.client import ContaAzulAPIError

    if ca_titulos is None:
        client = client or ContaAzulClient.para_empresa(empresa)
        try:
            ca = _titulos_ca_recebidos(empresa, client, data_de, data_ate)
        except ContaAzulAPIError as exc:
            erro_ca = erro_ca or str(exc)
            ca = {}
    else:
        ca = ca_titulos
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
    total_ca_tipo_r = sum(
        x['valor'] for x in ca.values() if x.get('categoria_tipo') == 'R'
    )
    total_ca_fora_tipo_r = total_ca - total_ca_tipo_r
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
    ca_sem_fluxo = (
        listar_ca_sem_contribuicao_fluxo_mes(empresa, data_de, data_ate, ca, sf)
        if ca
        else []
    )
    total_ca_sem_fluxo = sum(r['valor_ca'] for r in ca_sem_fluxo)
    valor_dif_parcelas = sum(
        abs(ca[pid]['valor'] - sf[pid]['valor'])
        for pid in set(ca.keys()) & set(sf.keys())
        if ca[pid].get('categoria_tipo') == 'R'
        and abs(ca[pid]['valor'] - sf[pid]['valor']) > Decimal('0.01')
    )

    fluxo_por_grupo = _fluxo_valores_grupo_receita(empresa, ano, mes)
    mapa_grupo_ca: dict[str, Decimal] = defaultdict(lambda: Decimal('0'))
    mapa_grupo_sf: dict[str, Decimal] = defaultdict(lambda: Decimal('0'))
    for info in ca.values():
        if info.get('categoria_tipo') != 'R':
            continue
        px = _prefixo_grupo(info['grupo']) or _prefixo_grupo(info.get('categoria_nome', ''))
        if px:
            mapa_grupo_ca[px] += info['valor']
    for info in sf.values():
        if info.get('categoria_tipo') != 'R':
            continue
        px = _prefixo_grupo(info['grupo']) or _prefixo_grupo(info.get('categoria_nome', ''))
        if px:
            mapa_grupo_sf[px] += info['valor']

    chaves_grupo = sorted(
        set(mapa_grupo_ca.keys())
        | set(mapa_grupo_sf.keys())
        | set(fluxo_por_grupo.keys()),
        key=lambda k: (len(k), k),
    )
    grupos_resumo: list[dict] = []
    for px in chaves_grupo:
        if not px.startswith('3.'):
            continue
        meta = fluxo_por_grupo.get(px) or {}
        rotulo = meta.get('rotulo') or px
        for lg in linhas:
            if lg.chave == px and lg.rotulo:
                rotulo = lg.rotulo
                break
        total_fluxo_g = meta.get('fluxo') or Decimal('0')
        tca = mapa_grupo_ca.get(px, Decimal('0'))
        tsf = mapa_grupo_sf.get(px, Decimal('0'))
        grupos_resumo.append({
            'chave': px,
            'rotulo': rotulo,
            'total_ca': tca,
            'total_sf': tsf,
            'total_fluxo': total_fluxo_g,
            'dif_ca_fluxo': tca - total_fluxo_g,
        })

    grupos_totais = {
        'total_ca': sum(g['total_ca'] for g in grupos_resumo),
        'total_fluxo': sum(g['total_fluxo'] for g in grupos_resumo),
        'dif_ca_fluxo': sum(g['dif_ca_fluxo'] for g in grupos_resumo),
    }

    return {
        'linhas': linhas,
        'grupos_resumo': grupos_resumo,
        'grupos_totais': grupos_totais,
        'total_ca': total_ca,
        'total_ca_tipo_r': total_ca_tipo_r,
        'total_ca_fora_tipo_r': total_ca_fora_tipo_r,
        'total_sf': total_sf,
        'diferenca_total': total_ca_tipo_r - total_sf,
        'fluxo_receita_linha': fluxo_receita,
        'fluxo_tipo_r_mapa': fluxo_tipo_r,
        'dif_ca_fluxo_receita': (total_ca_tipo_r - fluxo_receita) if ca else None,
        'sf_tipo_r_apenas': sf_so_tipo_r,
        'sf_fora_tipo_r': sf_sem_categoria_r,
        'cars_baixa_desalinhada': baixa_desalinhada,
        'impacto_baixa_unica': impacto_baixa,
        'ca_sem_fluxo': ca_sem_fluxo,
        'total_ca_sem_fluxo': total_ca_sem_fluxo,
        'n_ca_sem_fluxo': len(ca_sem_fluxo),
        'n_titulos_ca': len(ca),
        'n_titulos_ca_tipo_r': sum(
            1 for x in ca.values() if x.get('categoria_tipo') == 'R'
        ),
        'dif_ca_tipo_r_vs_sf_parcelas': total_ca_tipo_r - sf_so_tipo_r,
        'dif_sf_parcelas_vs_fluxo': sf_so_tipo_r - fluxo_receita,
        'impacto_ca_sem_fluxo_tipo_r': total_ca_sem_fluxo,
        'impacto_valor_divergente': valor_dif_parcelas,
        'erro_ca': erro_ca,
        'ca_ok': bool(ca) and not erro_ca,
        'data_de': data_de,
        'data_ate': data_ate,
    }


def _fluxo_valores_grupo_receita(empresa, ano: int, mes: int) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for lin in montar_linhas_planilha(empresa, ano):
        if lin.get('bloco') != 'receita' or lin.get('nivel') != 'grupo':
            continue
        px = _prefixo_grupo(lin.get('categoria') or '')
        if not px:
            continue
        out[px] = {
            'rotulo': lin.get('categoria') or px,
            'fluxo': lin['valores'][mes - 1],
        }
    return out