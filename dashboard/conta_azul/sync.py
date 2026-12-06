"""Importação de cadastros e lançamentos Conta Azul → models locais."""

from __future__ import annotations

import hashlib
import re
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, TypeVar

from django.db import IntegrityError, OperationalError, connection
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

T = TypeVar('T')


def _erro_db_transiente(exc: OperationalError) -> bool:
    """SQLite locked ou Postgres/Render (SSL EOF, conexão idle fechada)."""
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            'database is locked',
            'ssl syscall error',
            'eof detected',
            'server closed',
            'could not connect',
            'connection already closed',
            'connection timed out',
            'broken pipe',
            'connection reset',
        )
    )


def _com_retry_sqlite(fn: Callable[[], T], *, tentativas: int = 6) -> T:
    """Repete em falhas transitórias de DB (sync longo + API Conta Azul)."""
    from django.db import close_old_connections

    ultimo: Exception | None = None
    for i in range(tentativas):
        try:
            return fn()
        except OperationalError as exc:
            ultimo = exc
            if not _erro_db_transiente(exc):
                raise
            try:
                connection.close()
            except Exception:
                pass
            close_old_connections()
            time.sleep(min(2.0, 0.4 * (2 ** i)))
    assert ultimo is not None
    raise ultimo


def _renovar_conexao_db() -> None:
    from django.db import close_old_connections

    try:
        connection.close()
    except Exception:
        pass
    close_old_connections()

from categoria.models import Categoria, CentroCusto
from cliente.models import Cliente
from cobranca.models import Cobranca
from contasapagar.models import ContasaPagar
from contasareceber.models import ContaAReceber
from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
from dashboard.conta_azul.forma_pagamento_ca import (
    METODO_PAGAMENTO_CA,
    _cobranca_de_item,
    _texto_forma_pagamento_item,
)
from dashboard.conta_azul.nfse_prestador import importar_nfse_prestador_conta_azul
from dashboard.conta_azul.vendas_sync import (
    atualizar_nfse_com_vendas_importadas,
    importar_vendas_conta_azul,
)
from extrato.models import Banco, ContaBancaria, Lancamento
from fornecedor.models import Fornecedor


TIPO_CONTA_MAP = {
    'CONTA_CORRENTE': 'CONTA_CORRENTE',
    'POUPANCA': 'POUPANCA',
    'CAIXINHA': 'CAIXA',
    'INVESTIMENTO': 'INVESTIMENTO',
    'CARTAO_CREDITO': 'FATURA_CARTAO',
    'APLICACAO': 'INVESTIMENTO',
    'OUTROS': 'OUTROS',
}

STATUS_RECEITA_MAP = {
    'EM_ABERTO': 'pendente',
    'RECEBIDO': 'pago',
    'RECEBIDO_PARCIAL': 'pendente',
    'ATRASADO': 'vencido',
    'PERDIDO': 'cancelado',
    'RENEGOCIADO': 'pendente',
    'ACQUITTED': 'pago',
    'QUITADO': 'pago',
}

_RE_UUID = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
    re.IGNORECASE,
)
_RE_DESC_VENDA = re.compile(r'Venda\s+(\d+)', re.IGNORECASE)
_RE_DESC_NFSE = re.compile(r'NFS-e\s*:\s*(\d+)', re.IGNORECASE)
_RE_DESC_NFE = re.compile(r'NF-?e?\s*[:#]?\s*(\d+)', re.IGNORECASE)
_RE_DESC_NF = re.compile(r'(?:nota fiscal|\bnf\b)\s*[:#nº°]?\s*(\d+)', re.IGNORECASE)

# Limite de GET /parcelas/{id} por execução (NSU em títulos pagos; evita timeout no Render).
LIMITE_DETALHE_PARCELA_SYNC = 15
LIMITE_RECONCILIAR_CAP_STALE = 120
# Conta Azul: data_vencimento_de..ate na busca com filtro de pagamento, máx. 365 dias.
MAX_DIAS_JANELA_VENCIMENTO_CA_API = 365


def _janela_vencimento_busca_com_pagamento(data_de: date, data_ate: date) -> tuple[date, date]:
    """
    Intervalo de vencimento aceito pela API quando se filtra por data de pagamento/recebimento
    (máximo 365 dias — erro 400 se extrapolar).

    Estende o vencimento para depois do mês para não perder títulos recebidos no período
    com vencimento futuro (ex.: recebido em jan, vencimento em fev).
    """
    if data_ate < data_de:
        data_de, data_ate = data_ate, data_de
    margem_futura = timedelta(days=330)
    venc_ate = data_ate + margem_futura
    venc_de = venc_ate - timedelta(days=MAX_DIAS_JANELA_VENCIMENTO_CA_API - 1)
    return venc_de, venc_ate


def _janelas_vencimento_tiling(venc_min: date, venc_max: date) -> list[tuple[date, date]]:
    """Particiona [venc_min, venc_max] em fatias de até 365 dias (limite da API CA)."""
    if venc_max < venc_min:
        venc_min, venc_max = venc_max, venc_min
    janelas: list[tuple[date, date]] = []
    cur = venc_min
    for _ in range(24):
        if cur > venc_max:
            break
        ate = cur + timedelta(days=MAX_DIAS_JANELA_VENCIMENTO_CA_API - 1)
        if ate > venc_max:
            ate = venc_max
        janelas.append((cur, ate))
        cur = ate + timedelta(days=1)
    return janelas


def _janelas_vencimento_busca_receitas_pagamento(
    data_de: date,
    data_ate: date,
) -> list[tuple[date, date]]:
    """
    Janelas de vencimento (máx. 365 dias cada) para a busca com data de pagamento:
    cobre quitação atrasada e antecipada (recebido no mês com vencimento depois).
    """
    if data_ate < data_de:
        data_de, data_ate = data_ate, data_de
    margem = timedelta(days=330)
    return _janelas_vencimento_tiling(data_de - margem, data_ate + margem)


def _janela_vencimento_busca_por_competencia_mes(
    data_de: date,
    data_ate: date,
) -> tuple[date, date]:
    """
    Vencimento/competência no mês (ou pouco depois) — captura antecipação:
    recebido antes do vencimento (ex.: baixa 05/01, emissão 21/01).
    """
    if data_ate < data_de:
        data_de, data_ate = data_ate, data_de
    venc_de = data_de
    venc_ate = data_ate + timedelta(days=330)
    span = (venc_ate - venc_de).days + 1
    if span > MAX_DIAS_JANELA_VENCIMENTO_CA_API:
        venc_ate = venc_de + timedelta(days=MAX_DIAS_JANELA_VENCIMENTO_CA_API - 1)
    return venc_de, venc_ate


def _janela_vencimento_recebimento_antecipado(
    data_de: date,
    data_ate: date,
) -> tuple[date, date]:
    """Vencimento/competência logo após o mês — título quitado antes do vencimento."""
    if data_ate < data_de:
        data_de, data_ate = data_ate, data_de
    venc_de = data_de
    venc_ate = min(
        data_ate + timedelta(days=180),
        data_de + timedelta(days=MAX_DIAS_JANELA_VENCIMENTO_CA_API - 1),
    )
    return venc_de, venc_ate


def _data_vencimento_ou_competencia_item(item: dict) -> date | None:
    return (
        _parse_data(item.get('data_vencimento'))
        or _parse_data(item.get('data_competencia'))
        or _parse_data(item.get('data_emissao'))
    )


def _data_recebimento_resumo_item(item: dict) -> date | None:
    dt = _parse_data(
        item.get('data_pagamento') or item.get('data_baixa') or item.get('data_recebimento')
    )
    if dt:
        return dt
    return _data_pagamento_de_baixas(item)


def _recebimento_antecipado_em_relacao_vencimento(item: dict) -> bool:
    """Recebido antes do vencimento/competência (comum em cartão/PIX antecipado)."""
    data_pg = _data_recebimento_resumo_item(item)
    venc = _data_vencimento_ou_competencia_item(item)
    if not data_pg or not venc:
        return False
    return data_pg < venc


def _recebimento_antecipado_no_periodo(
    item: dict,
    data_de: date,
    data_ate: date,
) -> bool:
    data_pg = _data_recebimento_resumo_item(item)
    if not data_pg or not (data_de <= data_pg <= data_ate):
        return False
    return _recebimento_antecipado_em_relacao_vencimento(item)


def _precisa_detalhe_parcela_recebimento_antecipado(
    item: dict,
    data_de: date,
    data_ate: date,
) -> bool:
    """Busca GET quando a listagem não traz baixa mas o recebimento é antes do vencimento."""
    if _recebimento_antecipado_no_periodo(item, data_de, data_ate):
        return True
    venc = _data_vencimento_ou_competencia_item(item)
    if venc and data_de <= venc <= data_ate + timedelta(days=180):
        if _item_financeiro_pago(item) and _precisa_detalhe_parcela_data_pagamento(item):
            return True
    return False


def buscar_receitas_recebidas_periodo(
    client: ContaAzulClient,
    data_de: date,
    data_ate: date,
) -> list[dict]:
    """União de buscas na API — recebidos entre data_de e data_ate (regime de caixa)."""
    if data_ate < data_de:
        data_de, data_ate = data_ate, data_de
    params_base = {
        'data_pagamento_de': data_de.isoformat(),
        'data_pagamento_ate': data_ate.isoformat(),
        'pagina': 1,
        'tamanho_pagina': 100,
    }
    por_id: dict[str, dict] = {}
    for venc_de, venc_ate in _janelas_vencimento_busca_receitas_pagamento(data_de, data_ate):
        params = {
            **params_base,
            'data_vencimento_de': venc_de.isoformat(),
            'data_vencimento_ate': venc_ate.isoformat(),
        }
        for item in client.buscar_receitas(**params):
            pid = str(item.get('id') or item.get('id_parcela') or '').strip()
            if pid:
                por_id[pid] = item

    # Antecipação: recebido no início do mês, vencimento/competência depois (ex. 05/01 × 21/01).
    # Janela ancorada em data_de — não é igual à janela deslocada usada no tiling acima.
    venc_de, venc_ate = _janela_vencimento_busca_por_competencia_mes(data_de, data_ate)
    params_antecip = {
        **params_base,
        'data_vencimento_de': venc_de.isoformat(),
        'data_vencimento_ate': venc_ate.isoformat(),
    }
    for item in client.buscar_receitas(**params_antecip):
        pid = str(item.get('id') or item.get('id_parcela') or '').strip()
        if pid:
            por_id[pid] = item

    # A API às veis não cruza data_pagamento com vencimento futuro: busca só por vencimento
    # no mesmo mês (+ margem) e filtra recebimento no período localmente.
    venc_de, venc_ate = _janela_vencimento_recebimento_antecipado(data_de, data_ate)
    params_s_venc = {
        'data_vencimento_de': venc_de.isoformat(),
        'data_vencimento_ate': venc_ate.isoformat(),
        'pagina': 1,
        'tamanho_pagina': 100,
    }
    for item in client.buscar_receitas(**params_s_venc):
        pid = str(item.get('id') or item.get('id_parcela') or '').strip()
        if not pid or pid in por_id:
            continue
        if not _item_financeiro_pago(item):
            continue
        data_pg = _data_recebimento_item(item)
        if data_pg and data_de <= data_pg <= data_ate:
            por_id[pid] = item
            continue
        if _recebimento_antecipado_no_periodo(item, data_de, data_ate):
            por_id[pid] = item

    return list(por_id.values())


STATUS_DESPESA_MAP = {
    'EM_ABERTO': 'pendente',
    'PAGO': 'pago',
    'PAGO_PARCIAL': 'pendente',
    'ATRASADO': 'vencido',
    'CANCELADO': 'cancelado',
    'ACQUITTED': 'pago',
    'QUITADO': 'pago',
    'RECEBIDO': 'pago',
}


def _status_api_item(item: dict) -> str:
    return str(
        item.get('status_traduzido') or item.get('status') or item.get('situacao') or 'EM_ABERTO'
    ).upper().strip()


def _composicao_dict(raw) -> dict:
    return raw if isinstance(raw, dict) else {}


def _parse_tarifa_composicao(comp: dict) -> Decimal:
    return _parse_decimal(
        comp.get('taxa')
        or comp.get('tarifa')
        or comp.get('tarifas')
        or comp.get('valor_taxa')
    )


def _composicao_valores_item(item: dict) -> dict[str, Decimal]:
    """
    Agrega juros, multa, desconto, tarifa e valor bruto/líquido das baixas (ou do item).
    «Total Recebido» no CA = líquido após tarifa (regime de caixa).
    """
    juros = multa = desconto = tarifa = valor_bruto = valor_liquido = Decimal('0')
    baixas = [b for b in (item.get('baixas') or []) if isinstance(b, dict)]
    fontes = baixas if baixas else [item]
    for src in fontes:
        comp = _composicao_dict(
            src.get('valor_composicao') or src.get('composicao_valor'),
        )
        juros += _parse_decimal(comp.get('juros'))
        multa += _parse_decimal(comp.get('multa'))
        desconto += _parse_decimal(comp.get('desconto'))
        tarifa += _parse_tarifa_composicao(comp)
        valor_bruto += _parse_decimal(comp.get('valor_bruto'))
        vl = _parse_decimal(comp.get('valor_liquido'))
        if vl > 0:
            valor_liquido += vl
    return {
        'juros': juros,
        'multa': multa,
        'desconto': desconto,
        'tarifa': tarifa,
        'valor_bruto': valor_bruto,
        'valor_liquido': valor_liquido,
    }


def _tem_composicao_baixa(item: dict) -> bool:
    for baixa in item.get('baixas') or []:
        if not isinstance(baixa, dict):
            continue
        comp = baixa.get('valor_composicao') or baixa.get('composicao_valor')
        if isinstance(comp, dict) and any(comp.get(k) for k in ('juros', 'multa', 'desconto', 'valor_liquido')):
            return True
    comp = item.get('valor_composicao') or item.get('composicao_valor')
    return isinstance(comp, dict) and any(
        comp.get(k) for k in ('juros', 'multa', 'desconto', 'valor_liquido')
    )


def _valor_bruto_pago_item(item: dict) -> Decimal:
    """Valor da parcela / bruto antes de desconto (campo «pago» resumido da API)."""
    pago = _parse_decimal(item.get('pago') or item.get('valor_pago') or item.get('valorPago'))
    if pago > 0:
        return pago
    comp = _composicao_valores_item(item)
    if comp['valor_bruto'] > 0:
        return comp['valor_bruto']
    status = _status_api_item(item)
    if status in ('RECEBIDO', 'PAGO', 'ACQUITTED', 'QUITADO'):
        return _parse_decimal(item.get('total') or item.get('valor') or item.get('valor_liquido'))
    nao_pago = _parse_decimal(item.get('nao_pago'))
    total = _parse_decimal(item.get('total') or item.get('valor') or item.get('valor_liquido'))
    if total > 0 and nao_pago == 0:
        return total
    return Decimal('0')


def _valor_pago_cap_item(item: dict, *, status_local: str, valor_doc: Decimal) -> Decimal:
    """Valor pago para CAP / fluxo de caixa — evita gravar R$ 0 em título quitado."""
    if status_local != 'pago':
        return Decimal('0')
    vp = _total_pago_liquido_item(item)
    if vp > 0:
        return vp
    bruto = _valor_bruto_pago_item(item)
    if bruto > 0:
        return bruto
    if valor_doc > 0:
        return valor_doc
    return _parse_decimal(item.get('valor') or item.get('total'))


def _total_pago_liquido_item(item: dict) -> Decimal:
    """Total recebido/pago (regime de caixa), como «Total Recebido» no Conta Azul (após tarifa)."""
    comp = _composicao_valores_item(item)
    bruto = comp['valor_bruto'] if comp['valor_bruto'] > 0 else _valor_bruto_pago_item(item)
    if comp['valor_liquido'] > 0:
        vl = comp['valor_liquido']
        if comp['tarifa'] > 0 and bruto > 0 and abs(vl - bruto) < Decimal('0.02'):
            vl = bruto + comp['juros'] + comp['multa'] - comp['desconto'] - comp['tarifa']
        return vl
    vtl = _parse_decimal(item.get('valor_total_liquido'))
    if vtl > 0:
        return vtl
    liquido = bruto + comp['juros'] + comp['multa'] - comp['desconto'] - comp['tarifa']
    if liquido > 0:
        return liquido
    return _valor_bruto_pago_item(item)


def _valor_pago_item(item: dict) -> Decimal:
    """Compatível com código existente: retorna total líquido pago quando baixado."""
    if _item_financeiro_pago(item):
        return _total_pago_liquido_item(item)
    return _valor_bruto_pago_item(item)


def _map_status_receita(item: dict) -> str:
    st = _status_api_item(item)
    if st in STATUS_RECEITA_MAP:
        return STATUS_RECEITA_MAP[st]
    if _valor_pago_item(item) > 0:
        return 'pago'
    return 'pendente'


def _map_status_despesa(item: dict) -> str:
    st = _status_api_item(item)
    if st in STATUS_DESPESA_MAP:
        return STATUS_DESPESA_MAP[st]
    if _valor_pago_item(item) > 0:
        return 'pago'
    return 'pendente'


def _data_pagamento_de_baixas(item: dict) -> date | None:
    for baixa in reversed(item.get('baixas') or []):
        if not isinstance(baixa, dict):
            continue
        dt = _parse_data(
            baixa.get('data_pagamento')
            or baixa.get('data_baixa')
            or baixa.get('data')
        )
        if dt:
            return dt
    return None


def _item_financeiro_pago(item: dict) -> bool:
    """Indica título quitado/parcial sem chamar _valor_pago_item (evita recursão)."""
    if _status_api_item(item) in (
        'RECEBIDO', 'PAGO', 'ACQUITTED', 'QUITADO', 'RECEBIDO_PARCIAL', 'PAGO_PARCIAL',
    ):
        return True
    if _parse_decimal(item.get('pago') or item.get('valor_pago') or item.get('valorPago')) > 0:
        return True
    comp = _composicao_valores_item(item)
    if comp['valor_liquido'] > 0:
        return True
    if comp['valor_bruto'] > 0 and item.get('baixas'):
        return True
    if _data_pagamento_de_baixas(item):
        return True
    return False


def _data_pagamento_item(
    item: dict,
    fallback: date,
    *,
    so_recebimento_real: bool = False,
) -> date | None:
    dt = _parse_data(
        item.get('data_pagamento') or item.get('data_baixa') or item.get('data_recebimento')
    )
    if dt:
        return dt
    dt = _data_pagamento_de_baixas(item)
    if dt:
        return dt
    if so_recebimento_real:
        return None
    if _item_financeiro_pago(item):
        return (
            _parse_data(item.get('data_vencimento'))
            or _parse_data(item.get('data_competencia'))
            or fallback
        )
    return None


def _data_recebimento_item(item: dict) -> date | None:
    """Regime de caixa: só data de recebimento/baixa (nunca vencimento ou competência)."""
    return _data_pagamento_item(item, date.today(), so_recebimento_real=True)


def _parse_decimal(valor) -> Decimal:
    if valor is None or valor == '':
        return Decimal('0')
    try:
        return Decimal(str(valor).replace(',', '.'))
    except (InvalidOperation, ValueError):
        return Decimal('0')


def _parse_data(valor) -> date | None:
    if not valor:
        return None
    if isinstance(valor, date) and not isinstance(valor, datetime):
        return valor
    if isinstance(valor, datetime):
        return valor.date()
    s = str(valor)[:10]
    return parse_date(s)


def _cobranca_padrao() -> Cobranca:
    cob = Cobranca.objects.order_by('pk').first()
    if cob:
        return cob
    return Cobranca.objects.create(descricao='Conta Azul', tpag='99', formapgto='0')


def _cnpj_sintetico_conta_azul(empresa_id: int, identificador: str) -> str:
    """CNPJ único por empresa/fornecedor CA (fornecedores sem CNPJ na API)."""
    chave = f'ca-forn:{empresa_id}:{identificador}'.encode('utf-8')
    digest = hashlib.sha256(chave).hexdigest()
    nums = ''.join(c for c in digest if c.isdigit())
    while len(nums) < 14:
        nums += digest
    return nums[:14]


def _nome_fornecedor_item(item: dict) -> str:
    forn_raw = item.get('fornecedor')
    if isinstance(forn_raw, dict):
        nome = str(forn_raw.get('nome') or forn_raw.get('razao_social') or forn_raw.get('descricao') or '')
    elif isinstance(forn_raw, str):
        nome = forn_raw
    else:
        nome = ''
    if not nome:
        nome = str(item.get('nome_fornecedor') or 'Fornecedor CA')
    return nome.strip()[:200]


def _nome_cliente_item(empresa, item: dict) -> str:
    cli_raw = item.get('cliente') or item.get('pessoa') or item.get('pagador')
    if isinstance(cli_raw, dict):
        ca_id = str(cli_raw.get('id') or cli_raw.get('uuid') or '').strip()
        if ca_id:
            local = Cliente.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()
            if local:
                return local.razao[:200]
        nome = str(
            cli_raw.get('nome')
            or cli_raw.get('razao_social')
            or cli_raw.get('nome_fantasia')
            or cli_raw.get('descricao')
            or ''
        ).strip()
        if nome:
            return nome[:200]
    elif isinstance(cli_raw, str) and cli_raw.strip():
        return cli_raw.strip()[:200]
    nome = str(item.get('nome_cliente') or item.get('cliente_nome') or '').strip()
    if nome:
        return nome[:200]
    return 'Cliente CA'


def _aplicar_campos_da_descricao(item: dict) -> dict:
    """Extrai NF/venda da descrição da busca (sem GET extra por parcela)."""
    item = dict(item or {})
    desc = str(item.get('descricao') or '')
    if not desc:
        return item
    fatura = item.get('fatura')
    tem_nf = isinstance(fatura, dict) and str(fatura.get('numero') or '').strip() not in ('', '0')
    m_nf = _RE_DESC_NFSE.search(desc)
    if m_nf and not tem_nf:
        item['fatura'] = {'numero': m_nf.group(1), 'tipo_fatura': 'NFSE'}
    if not _numero_fatura_item(item):
        for rx in (_RE_DESC_NFE, _RE_DESC_NF):
            m = rx.search(desc)
            if m:
                item['fatura'] = {'numero': m.group(1), 'tipo_fatura': 'NFE'}
                break
    evento = item.get('evento') if isinstance(item.get('evento'), dict) else {}
    tem_venda = bool(str(evento.get('codigo_referencia') or item.get('codigo_venda') or '').strip())
    m_v = _RE_DESC_VENDA.search(desc)
    if m_v and not tem_venda:
        ev = dict(evento)
        ev['codigo_referencia'] = m_v.group(1)
        item['evento'] = ev
    return item


def _item_receita_pago(item: dict) -> bool:
    status = str(item.get('status') or '').upper()
    if status in ('RECEBIDO', 'ACQUITTED', 'QUITADO', 'PAGO', 'RECEBIDO_PARCIAL'):
        return True
    try:
        return Decimal(str(item.get('pago') or 0)) > 0
    except (InvalidOperation, TypeError, ValueError):
        return False


def _precisa_detalhe_parcela(
    item: dict,
    *,
    data_de: date | None = None,
    data_ate: date | None = None,
) -> bool:
    """Detalhe para obter data de recebimento (dinheiro/sem NSU) e baixas."""
    if data_de and data_ate and _precisa_detalhe_parcela_recebimento_antecipado(item, data_de, data_ate):
        return True
    if not _item_financeiro_pago(item):
        return False
    if _precisa_detalhe_parcela_data_pagamento(item):
        return True
    return _item_receita_pago(item) and not _nsu_receita_item(item)


def _precisa_detalhe_parcela_data_pagamento(item: dict) -> bool:
    """Detalhe quando o resumo da busca não traz data/valor de baixa (conferência com o Realizado)."""
    if not _item_financeiro_pago(item):
        return False
    if not _parse_data(
        item.get('data_pagamento') or item.get('data_baixa') or item.get('data_recebimento')
    ) and not _data_pagamento_de_baixas(item):
        return True
    if not _tem_composicao_baixa(item):
        bruto = _valor_bruto_pago_item(item)
        if bruto > 0:
            return True
    comp = _composicao_valores_item(item)
    if comp['tarifa'] <= 0 and _item_financeiro_pago(item) and _valor_bruto_pago_item(item) > 0:
        return True
    return False


def _precisa_detalhe_parcela_despesa(item: dict) -> bool:
    """Detalhe da parcela traz baixas com data_pagamento, desconto e juros reais."""
    if not _item_financeiro_pago(item):
        return False
    if not _parse_data(item.get('data_pagamento') or item.get('data_baixa')) and not _data_pagamento_de_baixas(item):
        return True
    if not _tem_composicao_baixa(item):
        return True
    return False


def _mesclar_item_receita(item_busca: dict, item_detalhe: dict) -> dict:
    """Detalhe da parcela (GET por id) sobrescreve campos ausentes no buscar."""
    merged = dict(item_busca or {})
    for key, val in (item_detalhe or {}).items():
        if val is None or val == '' or val == []:
            continue
        merged[key] = val
    return merged


def _enriquecer_item_receita(
    client: ContaAzulClient,
    item: dict,
    cache: dict[str, dict],
) -> dict:
    parcela_id = str(item.get('id') or item.get('id_parcela') or '').strip()
    if not parcela_id:
        return item
    if parcela_id not in cache:
        try:
            cache[parcela_id] = client.buscar_parcela_por_id(parcela_id)
        except ContaAzulAPIError:
            cache[parcela_id] = {}
    detalhe = cache.get(parcela_id) or {}
    if not detalhe:
        return item
    return _mesclar_item_receita(item, detalhe)


def _numero_fatura_item(item: dict) -> str:
    fatura = item.get('fatura')
    if isinstance(fatura, dict):
        for key in ('numero', 'numero_nota', 'numero_nf', 'rps'):
            val = fatura.get(key)
            if val is not None and str(val).strip() not in ('', '0'):
                return str(val).strip()
    for key in ('numero_nota_fiscal', 'numero_nf', 'numero_nota'):
        val = item.get(key)
        if val is not None and str(val).strip() not in ('', '0'):
            return str(val).strip()
    return ''


def _numero_venda_item(item: dict) -> str:
    evento = item.get('evento') if isinstance(item.get('evento'), dict) else {}
    codigo = str(evento.get('codigo_referencia') or item.get('codigo_referencia') or '').strip()
    if codigo:
        return codigo
    venda = item.get('venda')
    if isinstance(venda, dict):
        for key in ('numero', 'codigo', 'numero_venda'):
            val = venda.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
    for key in ('numero_venda', 'codigo_venda'):
        val = item.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ''


def _numero_nota_item(item: dict) -> str:
    nota = item.get('nota')
    if isinstance(nota, dict):
        for key in ('numero', 'numero_nota', 'numero_nf', 'numero_nfe', 'numero_nota_fiscal'):
            val = nota.get(key)
            if val is not None and str(val).strip() not in ('', '0'):
                return str(val).strip()
    elif nota is not None and str(nota).strip() not in ('', '0'):
        s = str(nota).strip()
        if not _RE_UUID.match(s):
            return s
    return ''


def _documento_despesa_item(item: dict) -> str:
    """Nota fiscal de entrada; sem NF permanece em branco (nunca UUID da parcela)."""
    doc = _numero_fatura_item(item)
    if doc:
        return doc[:15]
    doc = _numero_nota_item(item)
    if doc:
        return doc[:15]
    bruto = str(item.get('documento') or item.get('numero_documento') or '').strip()
    if bruto and not _RE_UUID.match(bruto):
        return bruto[:15]
    return ''


def _documento_receita_item(item: dict) -> str:
    """Nota fiscal; se não houver, número/código da venda."""
    doc = _numero_fatura_item(item)
    if doc:
        return doc[:50]
    desc = str(item.get('descricao') or item.get('observacao') or '')
    for rx in (_RE_DESC_NFSE, _RE_DESC_NFE, _RE_DESC_NF):
        m = rx.search(desc)
        if m:
            return m.group(1)[:50]
    doc = _numero_venda_item(item)
    if doc:
        return doc[:50]
    bruto = str(item.get('documento') or item.get('numero_documento') or '').strip()
    if bruto and not _RE_UUID.match(bruto):
        return bruto[:50]
    return ''


def _nsu_receita_item(item: dict) -> str:
    for key in ('nsu', 'numero_nsu', 'numero_autorizacao', 'autorizacao', 'codigo_autorizacao'):
        val = str(item.get(key) or '').strip()
        if val and not _RE_UUID.match(val):
            return val[:100]
    for baixa in reversed(item.get('baixas') or []):
        if not isinstance(baixa, dict):
            continue
        val = str(baixa.get('nsu') or baixa.get('numero_autorizacao') or '').strip()
        if val:
            return val[:100]
    return ''


def _id_conta_financeira_item(item: dict) -> str:
    raw = item.get('conta_financeira') or item.get('conta') or item.get('conta_bancaria')
    if isinstance(raw, dict):
        return str(raw.get('id') or raw.get('uuid') or '').strip()
    return str(item.get('id_conta_financeira') or raw or '').strip()


def _documento_pessoa(item: dict) -> str:
    doc = str(
        item.get('documento')
        or item.get('cnpj')
        or item.get('cpf')
        or item.get('numero_documento')
        or ''
    ).strip()
    return ''.join(c for c in doc if c.isdigit())


def _telefone_pessoa(item: dict, *, max_len: int = 11) -> str:
    tel = str(
        item.get('telefone_celular')
        or item.get('telefone_comercial')
        or item.get('telefone')
        or ''
    ).strip()
    digits = ''.join(c for c in tel if c.isdigit())
    if not digits:
        return '0' * min(max_len, 11)
    return digits[:max_len]


def _endereco_pessoa(item: dict) -> dict:
    enderecos = item.get('enderecos') or []
    if not enderecos or not isinstance(enderecos[0], dict):
        return {}
    e = enderecos[0]
    cidade = str(e.get('cidade') or '').strip()
    uf = str(e.get('estado') or e.get('uf') or '').strip()
    cidade_uf = f'{cidade} — {uf}'.strip(' —')
    return {
        'logradouro': str(e.get('logradouro') or '')[:200],
        'numero': str(e.get('numero') or '')[:30],
        'complemento': str(e.get('complemento') or '')[:120],
        'bairro': str(e.get('bairro') or '')[:100],
        'cidade_uf': cidade_uf[:200],
        'cep': ''.join(c for c in str(e.get('cep') or '') if c.isdigit())[:15],
    }


def _codigo_externo_ca(item: dict, ca_id: str) -> str:
    codigo = str(item.get('codigo') or item.get('codigo_pessoa') or '').strip()
    if codigo:
        return codigo[:50]
    return f'CA-{ca_id}'[:50]


def importar_clientes(empresa, client: ContaAzulClient, *, dry_run: bool = False) -> dict:
    stats = {'criados': 0, 'atualizados': 0, 'erros': 0}
    try:
        itens = client.buscar_clientes()
    except ContaAzulAPIError as exc:
        return {**stats, 'erro': str(exc)}
    for item in itens:
        ca_id = str(item.get('id') or item.get('uuid') or '').strip()
        if not ca_id:
            stats['erros'] += 1
            continue
        if dry_run:
            stats['criados'] += 1
            continue
        nome = str(item.get('nome') or item.get('nome_fantasia') or 'Cliente CA').strip()[:50]
        doc = _documento_pessoa(item)
        if not doc:
            doc = _cnpj_sintetico_conta_azul(empresa.pk, f'cli:{ca_id}')[:14]
        else:
            doc = doc[:14]
        telefone = _telefone_pessoa(item)
        try:
            obj = Cliente.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()
            if not obj and doc:
                obj = Cliente.objects.filter(empresa=empresa, cnpj=doc).first()
            if not obj:
                obj = Cliente.objects.filter(empresa=empresa, razao__iexact=nome, conta_azul_id='').first()
            if obj:
                obj.conta_azul_id = ca_id
                obj.razao = nome
                obj.cnpj = doc
                obj.telefone = telefone
                obj.codigo_externo = _codigo_externo_ca(item, ca_id)
                obj.save()
                stats['atualizados'] += 1
            else:
                Cliente.objects.create(
                    empresa=empresa,
                    conta_azul_id=ca_id,
                    razao=nome,
                    cnpj=doc,
                    telefone=telefone,
                    codigo_externo=_codigo_externo_ca(item, ca_id),
                )
                stats['criados'] += 1
        except IntegrityError:
            stats['erros'] += 1
    return stats


def importar_fornecedores(empresa, client: ContaAzulClient, *, dry_run: bool = False) -> dict:
    stats = {'criados': 0, 'atualizados': 0, 'erros': 0}
    try:
        itens = client.buscar_fornecedores()
    except ContaAzulAPIError as exc:
        return {**stats, 'erro': str(exc)}
    for item in itens:
        ca_id = str(item.get('id') or item.get('uuid') or '').strip()
        if not ca_id:
            stats['erros'] += 1
            continue
        if dry_run:
            stats['criados'] += 1
            continue
        try:
            criado = _salvar_fornecedor_pessoa(empresa, item, ca_id)
            if criado:
                stats['criados'] += 1
            else:
                stats['atualizados'] += 1
        except IntegrityError:
            stats['erros'] += 1
    return stats


def _salvar_fornecedor_pessoa(empresa, item: dict, ca_id: str) -> bool:
    """Salva/atualiza fornecedor a partir de pessoa CA. Retorna True se criou."""
    nome = str(item.get('nome') or item.get('nome_fantasia') or 'Fornecedor CA').strip()[:200]
    nome_fantasia = str(item.get('nome_fantasia') or '')[:200]
    doc = _documento_pessoa(item)
    if not doc:
        doc = _cnpj_sintetico_conta_azul(empresa.pk, f'forn:{ca_id}')
    end = _endereco_pessoa(item)
    email = str(item.get('email') or '')[:254]
    defaults = {
        'razao': nome,
        'nome_fantasia': nome_fantasia,
        'cnpj': doc[:20],
        'telefone': _telefone_pessoa(item, max_len=20),
        'conta_azul_id': ca_id,
        'codigo_externo': _codigo_externo_ca(item, ca_id),
        'endereco_eletronico': email,
        **end,
    }
    obj = Fornecedor.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()
    if not obj and doc:
        obj = Fornecedor.objects.filter(empresa=empresa, cnpj=doc).first()
    if not obj:
        obj = Fornecedor.objects.filter(empresa=empresa, razao__iexact=nome, conta_azul_id='').first()
    if obj:
        for key, val in defaults.items():
            setattr(obj, key, val)
        obj.save()
        return False
    Fornecedor.objects.create(empresa=empresa, **defaults)
    return True


def _fornecedor_de_item(empresa, item: dict) -> Fornecedor | None:
    ca_id = ''
    forn_raw = item.get('fornecedor')
    if isinstance(forn_raw, dict):
        ca_id = str(forn_raw.get('id') or forn_raw.get('uuid') or '').strip()
    if not ca_id:
        ca_id = str(item.get('id_fornecedor') or item.get('fornecedor_id') or '').strip()
    if ca_id:
        obj = Fornecedor.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()
        if obj:
            return obj
        obj = Fornecedor.objects.filter(empresa=empresa, codigo_externo=f'CA-{ca_id}'[:50]).first()
        if obj:
            return obj
    nome = _nome_fornecedor_item(item)
    obj = Fornecedor.objects.filter(empresa=empresa, razao__iexact=nome).first()
    if obj:
        return obj
    if ca_id:
        try:
            return Fornecedor.objects.create(
                empresa=empresa,
                razao=nome[:200],
                cnpj=_cnpj_sintetico_conta_azul(empresa.pk, f'forn:{ca_id}'),
                conta_azul_id=ca_id,
                codigo_externo=f'CA-{ca_id}'[:50],
            )
        except IntegrityError:
            return Fornecedor.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()
    cnpj_api = _documento_pessoa(item if isinstance(forn_raw, dict) else {'documento': item.get('documento_fornecedor')})
    if cnpj_api and len(cnpj_api) >= 11:
        obj = Fornecedor.objects.filter(empresa=empresa, cnpj=cnpj_api).first()
        if obj:
            return obj
        try:
            return Fornecedor.objects.create(
                empresa=empresa,
                razao=nome[:200],
                cnpj=cnpj_api[:20],
                conta_azul_id=ca_id,
                codigo_externo=f'CA-{ca_id}'[:50] if ca_id else '',
            )
        except IntegrityError:
            return Fornecedor.objects.filter(empresa=empresa, cnpj=cnpj_api).first()
    cnpj = _cnpj_sintetico_conta_azul(empresa.pk, ca_id or nome)
    obj = Fornecedor.objects.filter(empresa=empresa, cnpj=cnpj).first()
    if obj:
        return obj
    try:
        return Fornecedor.objects.create(
            empresa=empresa,
            razao=nome[:200],
            cnpj=cnpj,
            conta_azul_id=ca_id,
            codigo_externo=f'CA-{ca_id}'[:50] if ca_id else '',
        )
    except IntegrityError:
        return Fornecedor.objects.filter(empresa=empresa, cnpj=cnpj).first()


def _banco_de_item(item: dict) -> Banco:
    codigo = str(item.get('codigo_banco') or '').strip()
    nome_banco = str(item.get('banco') or 'OUTROS').replace('_', ' ').title()
    if codigo:
        b = Banco.objects.filter(codigo=codigo).first()
        if b:
            return b
        return Banco.objects.create(codigo=codigo, nome=nome_banco[:120])
    b = Banco.objects.filter(nome__iexact=nome_banco).first()
    if b:
        return b
    return Banco.objects.create(nome=nome_banco[:120], codigo=codigo or '')


def _extrair_saldo_ca(dados) -> Decimal | None:
    if dados is None:
        return None
    if isinstance(dados, (int, float, str)):
        return _parse_decimal(dados)
    if not isinstance(dados, dict):
        return None
    for key in ('saldo_atual', 'saldo', 'valor', 'total', 'saldo_disponivel'):
        if key in dados and dados[key] is not None and dados[key] != '':
            return _parse_decimal(dados[key])
    for key in ('saldo_atual', 'saldo', 'dados'):
        nested = dados.get(key)
        if isinstance(nested, dict):
            saldo = _extrair_saldo_ca(nested)
            if saldo is not None:
                return saldo
    return None


def _gravar_saldo_conta_azul(conta: ContaBancaria, saldo: Decimal) -> None:
    conta.saldo_conta_azul = saldo
    conta.saldo_conta_azul_em = timezone.now()
    conta.save(update_fields=['saldo_conta_azul', 'saldo_conta_azul_em'])


def _atualizar_saldo_conta_api(conta: ContaBancaria, client: ContaAzulClient) -> bool:
    if not conta.conta_azul_id:
        return False
    try:
        payload = client.buscar_saldo_atual_conta(conta.conta_azul_id)
    except ContaAzulAPIError:
        return False
    saldo = _extrair_saldo_ca(payload)
    if saldo is None:
        return False
    _gravar_saldo_conta_azul(conta, saldo)
    return True


def _conta_preservar_na_sync_conta_azul(conta: ContaBancaria) -> bool:
    """Caixa inativo no acerto: cadastro local não é sobrescrito pela sync."""
    if getattr(conta, 'inativo_acerto_caixa', False):
        return True
    if (conta.status or 'A') != 'I':
        return False
    if conta.tipo in ('CAIXA', 'OUTROS'):
        return True
    return 'caixa' in (conta.descricao or '').lower()


def importar_saldos_contas(empresa, client: ContaAzulClient, *, dry_run: bool = False) -> dict:
    stats = {'criados': 0, 'atualizados': 0, 'erros': 0}
    contas = ContaBancaria.objects.filter(empresa=empresa).exclude(conta_azul_id='')
    for conta in contas:
        if _conta_preservar_na_sync_conta_azul(conta):
            continue
        if dry_run:
            stats['atualizados'] += 1
            continue
        if _atualizar_saldo_conta_api(conta, client):
            stats['atualizados'] += 1
        else:
            stats['erros'] += 1
    return stats


def _upsert_conta_bancaria(
    empresa,
    item: dict,
    *,
    dry_run: bool = False,
    client: ContaAzulClient | None = None,
) -> tuple[bool, bool]:
    """Retorna (criado, ok). ok=False se ignorado por erro."""
    ca_id = str(item.get('id') or '').strip()
    if not ca_id:
        return False, False
    banco = _banco_de_item(item)
    agencia = str(item.get('agencia') or '').strip()[:20] or ''
    conta_num = str(item.get('numero') or item.get('conta') or '').strip()[:30] or ''
    if not conta_num:
        conta_num = f'CA-{ca_id[:12]}'
    tipo_api = str(item.get('tipo') or '').strip().upper().replace('-', '_').replace(' ', '_')
    tipo = TIPO_CONTA_MAP.get(tipo_api, 'CONTA_CORRENTE')
    defaults = {
        'banco': banco,
        'agencia': agencia or None,
        'conta': conta_num,
        'descricao': str(item.get('nome') or item.get('descricao') or f'Conta CA {ca_id[:8]}')[:200],
        'tipo': tipo,
        'status': 'A' if item.get('ativo', True) else 'I',
        'conta_azul_id': ca_id,
    }
    if dry_run:
        return True, True

    obj = ContaBancaria.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()
    if not obj:
        obj = ContaBancaria.objects.filter(
            empresa=empresa,
            banco=banco,
            agencia=defaults['agencia'],
            conta=defaults['conta'],
        ).first()
    if not obj:
        desc = defaults['descricao']
        obj = ContaBancaria.objects.filter(
            empresa=empresa,
            conta_azul_id='',
            descricao__iexact=desc,
        ).first()

    if obj:
        if _conta_preservar_na_sync_conta_azul(obj):
            return False, True
        for key, val in defaults.items():
            setattr(obj, key, val)
        try:
            obj.save()
        except IntegrityError:
            obj.conta = f'{conta_num}-{ca_id[:6]}'
            obj.save()
        _aplicar_saldo_conta_item(obj, item, client)
        return False, True

    try:
        obj = ContaBancaria.objects.create(empresa=empresa, **defaults)
        _aplicar_saldo_conta_item(obj, item, client)
        return True, True
    except IntegrityError:
        obj = ContaBancaria.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()
        if obj:
            _aplicar_saldo_conta_item(obj, item, client)
            return False, True
        defaults['conta'] = f'{conta_num}-{ca_id[:6]}'
        obj = ContaBancaria.objects.create(empresa=empresa, **defaults)
        _aplicar_saldo_conta_item(obj, item, client)
        return True, True


def _aplicar_saldo_conta_item(
    conta: ContaBancaria,
    item: dict,
    client: ContaAzulClient | None,
) -> None:
    saldo = _extrair_saldo_ca(item)
    if saldo is not None:
        _gravar_saldo_conta_azul(conta, saldo)
        return
    if client and conta.conta_azul_id:
        _atualizar_saldo_conta_api(conta, client)


def _id_categoria_ca(item: dict) -> str:
    return str(item.get('id') or item.get('uuid') or '').strip()


def _id_pai_categoria_ca(item: dict) -> str:
    pai = item.get('categoria_pai')
    if isinstance(pai, dict):
        return str(pai.get('id') or pai.get('uuid') or '').strip()
    return str(pai or '').strip()


def _rotulo_categoria_ca(item: dict) -> str:
    """Nome exibido no Conta Azul (já inclui código quando aplicável)."""
    nome = str(item.get('nome') or item.get('descricao') or '').strip()
    codigo = str(item.get('codigo') or '').strip()
    if codigo and nome and not nome.startswith(codigo):
        return f'{codigo} - {nome}'[:100]
    return (nome or codigo)[:100]


def _grupo_categoria_ca(item: dict, por_id: dict[str, dict]) -> str:
    """Grupo = nome da categoria pai ('Aparecer dentro da categoria' no CA)."""
    pai_id = _id_pai_categoria_ca(item)
    if pai_id:
        pai = por_id.get(pai_id) or por_id.get(pai_id.lower())
        if pai:
            return _rotulo_categoria_ca(pai)
    pai_raw = item.get('categoria_pai')
    if isinstance(pai_raw, dict):
        return _rotulo_categoria_ca(pai_raw)
    return ''


def _categoria_eh_estorno_receita_ca(item: dict, grupo: str = '') -> bool:
    """Grupo/plano 4.00 — estorno da receita (Conta Azul)."""
    codigo = str(item.get('codigo') or '').strip().upper().replace(',', '.')
    grupo_u = (grupo or '').strip().upper().replace(',', '.')
    nome = str(item.get('nome') or item.get('descricao') or '').strip().upper()
    if codigo.startswith('4.00') or grupo_u.startswith('4.00'):
        return True
    if 'ESTORNO' in nome and codigo.startswith('4.'):
        return codigo.startswith('4.00')
    return False


def _tipo_categoria_ca(item: dict, grupo: str = '') -> str:
    if _categoria_eh_estorno_receita_ca(item, grupo):
        return 'T'
    tipo_api = str(item.get('tipo') or '').upper()
    return 'R' if tipo_api == 'RECEITA' else 'D'


def importar_categorias(empresa, client: ContaAzulClient, *, dry_run: bool = False) -> dict:
    stats = {'criados': 0, 'atualizados': 0, 'grupos': 0, 'preservadas': 0, 'erros': 0}
    try:
        itens = client.buscar_categorias(apenas_filhos=False)
    except ContaAzulAPIError as exc:
        return {**stats, 'erro': str(exc)}

    por_id = {_id_categoria_ca(i): i for i in itens if _id_categoria_ca(i)}
    por_id.update({k.lower(): v for k, v in por_id.items()})
    pais_com_filhos: set[str] = set()
    for item in itens:
        pai_id = _id_pai_categoria_ca(item)
        if pai_id:
            pais_com_filhos.add(pai_id)
            pais_com_filhos.add(pai_id.lower())

    for item in itens:
        ca_id = _id_categoria_ca(item)
        nome = str(item.get('nome') or item.get('descricao') or 'Sem nome')[:100]
        grupo = _grupo_categoria_ca(item, por_id)
        tipo = _tipo_categoria_ca(item, grupo)
        sintetico = 'S' if ca_id in pais_com_filhos or ca_id.lower() in pais_com_filhos else 'A'
        codigo = str(item.get('codigo') or '').strip()[:30]
        if not ca_id:
            stats['erros'] += 1
            continue
        if dry_run:
            stats['criados'] += 1
            if grupo:
                stats['grupos'] += 1
            continue
        try:
            obj = Categoria.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()
            if not obj:
                obj = Categoria.objects.filter(
                    empresa=empresa,
                    nome__iexact=nome,
                    tipo=tipo,
                ).filter(conta_azul_id='').first()
            if obj and obj.bloquear_sync_conta_azul:
                stats['preservadas'] += 1
                continue
            if obj:
                obj.conta_azul_id = ca_id
                obj.nome = nome
                if tipo in ('R', 'D', 'T'):
                    obj.tipo = tipo
                obj.classificacao = codigo or obj.classificacao or nome[:30]
                obj.sintetico = sintetico
                if grupo:
                    if obj.grupo != grupo:
                        stats['grupos'] += 1
                    obj.grupo = grupo
                obj.save()
                stats['atualizados'] += 1
            else:
                Categoria.objects.create(
                    empresa=empresa,
                    conta_azul_id=ca_id,
                    nome=nome,
                    tipo=tipo,
                    grupo=grupo or None,
                    classificacao=codigo or nome[:30],
                    sintetico=sintetico,
                )
                stats['criados'] += 1
                if grupo:
                    stats['grupos'] += 1
        except IntegrityError:
            stats['erros'] += 1
    return stats


def importar_centros_custo(empresa, client: ContaAzulClient, *, dry_run: bool = False) -> dict:
    stats = {'criados': 0, 'atualizados': 0, 'erros': 0}
    try:
        itens = client.buscar_centros_custo()
    except ContaAzulAPIError as exc:
        return {**stats, 'erro': str(exc)}
    for item in itens:
        ca_id = str(item.get('id') or '').strip()
        nome = str(item.get('nome') or 'Centro')[:200]
        if not ca_id:
            stats['erros'] += 1
            continue
        if dry_run:
            stats['criados'] += 1
            continue
        _, created = CentroCusto.objects.update_or_create(
            empresa=empresa,
            conta_azul_id=ca_id,
            defaults={
                'nome': nome,
                'ativo': bool(item.get('ativo', True)),
                'codigo': str(item.get('codigo') or '')[:60],
            },
        )
        stats['criados' if created else 'atualizados'] += 1
    return stats


def importar_contas_financeiras(empresa, client: ContaAzulClient, *, dry_run: bool = False) -> dict:
    stats = {'criados': 0, 'atualizados': 0, 'erros': 0}
    try:
        itens = client.buscar_contas_financeiras()
    except ContaAzulAPIError as exc:
        return {**stats, 'erro': str(exc)}
    for item in itens:
        ca_id = str(item.get('id') or '').strip()
        if not ca_id:
            stats['erros'] += 1
            continue
        if dry_run:
            stats['criados'] += 1
            continue
        try:
            criado, ok = _upsert_conta_bancaria(empresa, item, dry_run=dry_run, client=client)
            if not ok:
                stats['erros'] += 1
            elif criado:
                stats['criados'] += 1
            else:
                stats['atualizados'] += 1
        except IntegrityError:
            stats['erros'] += 1
    if not dry_run:
        saldos = importar_saldos_contas(empresa, client, dry_run=False)
        stats['saldos_atualizados'] = saldos.get('atualizados', 0)
        stats['saldos_erros'] = saldos.get('erros', 0)
    return stats


def _categoria_por_ca(empresa, ca_id: str):
    if not ca_id:
        return None
    cat = Categoria.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()
    if cat:
        return cat
    return Categoria.objects.filter(empresa=empresa, conta_azul_id__iexact=ca_id.strip()).first()


def _centro_custo_por_ca(empresa, ca_id: str):
    if not ca_id:
        return None
    cc = CentroCusto.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()
    if cc:
        return cc
    return CentroCusto.objects.filter(empresa=empresa, conta_azul_id__iexact=ca_id.strip()).first()


def _centro_custo_de_item(
    empresa,
    item: dict,
    cache: dict[str, CentroCusto | None],
) -> CentroCusto | None:
    """Primeiro centro de custo do item CA (campo ``centros_de_custo``)."""
    centros = item.get('centros_de_custo') or item.get('centro_de_custo') or []
    if isinstance(centros, dict):
        centros = [centros]
    if not centros or not isinstance(centros[0], dict):
        return None
    cc_raw = centros[0]
    ca_id = str(cc_raw.get('id') or '').strip()
    if not ca_id:
        return None
    if ca_id not in cache:
        cc = _centro_custo_por_ca(empresa, ca_id)
        if not cc:
            nome = str(cc_raw.get('nome') or 'Centro de custo')[:200]
            cc, _ = CentroCusto.objects.get_or_create(
                empresa=empresa,
                conta_azul_id=ca_id,
                defaults={
                    'nome': nome,
                    'ativo': True,
                    'codigo': str(cc_raw.get('codigo') or '')[:60],
                },
            )
        cache[ca_id] = cc
    return cache[ca_id]


def _conta_por_ca(empresa, ca_id: str):
    if not ca_id:
        return None
    return ContaBancaria.objects.filter(empresa=empresa, conta_azul_id=ca_id).first()


def _params_busca_receitas(
    data_de: date,
    data_ate: date,
    *,
    por_recebimento: bool = False,
) -> dict:
    """Monta filtros da API CA. Por recebimento usa data de pagamento (regime de caixa)."""
    params: dict = {'pagina': 1, 'tamanho_pagina': 100}
    if por_recebimento:
        params['data_pagamento_de'] = data_de.isoformat()
        params['data_pagamento_ate'] = data_ate.isoformat()
        venc_de, venc_ate = _janela_vencimento_busca_com_pagamento(data_de, data_ate)
        params['data_vencimento_de'] = venc_de.isoformat()
        params['data_vencimento_ate'] = venc_ate.isoformat()
    else:
        params['data_vencimento_de'] = data_de.isoformat()
        params['data_vencimento_ate'] = data_ate.isoformat()
    return params


def _car_ja_tem_baixa_equivalente(car, data_rec, valor) -> bool:
    """Evita segunda baixa idêntica (data + valor) no mesmo CAR."""
    from datetime import date as date_type

    if not isinstance(data_rec, date_type):
        return False
    alvo = (valor or Decimal('0')).quantize(Decimal('0.01'))
    for b in car.baixas.all():
        bv = (b.valor_recebido or Decimal('0')).quantize(Decimal('0.01'))
        if b.data_recebimento == data_rec and bv == alvo:
            return True
    return False


def _garantir_baixas_cars_pagos_importados(empresa, cars: list) -> int:
    """Cria baixa única quando o CAR está pago mas só tinha data no cadastro (ex.: dinheiro)."""
    from contasareceber.models import BaixaContaAReceber

    n = 0
    for car in cars:
        if car.status not in ('pago', 'cartao'):
            continue
        if not car.data_recebimento:
            continue
        vr = car.valor_recebido or car.valor_a_receber or Decimal('0')
        if _car_ja_tem_baixa_equivalente(car, car.data_recebimento, vr):
            continue
        BaixaContaAReceber.objects.create(
            conta_a_receber=car,
            empresa=empresa,
            data_recebimento=car.data_recebimento,
            valor_recebido=vr,
            desconto=car.desconto or Decimal('0'),
            juros=car.juros or Decimal('0'),
            tarifas=car.tarifas or Decimal('0'),
            tipo_baixa='total',
        )
        n += 1
    return n


def sincronizar_baixas_unicas_com_car(empresa, cars: list) -> int:
    """
    Atualiza baixa única sem extrato para refletir CAR pós-CA (Total Recebido líquido, tarifa).
    O fluxo mensal usa BaixaContaAReceber.valor_recebido — deve bater com o Realizado do CA.
    """
    from django.db.models import Count

    from contasareceber.models import BaixaContaAReceber

    ids = [c.pk for c in cars if c.pk]
    if not ids:
        return 0
    qs = (
        ContaAReceber.objects.filter(empresa=empresa, pk__in=ids)
        .annotate(n_baixas=Count('baixas'))
        .filter(n_baixas=1)
        .prefetch_related('baixas__extrato_movimentos')
    )
    n = 0
    for car in qs:
        if car.status not in ('pago', 'cartao') or not car.data_recebimento:
            continue
        b = car.baixas.first()
        if not b or b.extrato_movimentos.exists():
            continue
        alvo_v = car.valor_recebido or Decimal('0')
        alvo_desc = car.desconto or Decimal('0')
        alvo_juros = car.juros or Decimal('0')
        alvo_tar = car.tarifas or Decimal('0')
        mudou = (
            b.data_recebimento != car.data_recebimento
            or abs((b.valor_recebido or Decimal('0')) - alvo_v) > Decimal('0.01')
            or abs((b.desconto or Decimal('0')) - alvo_desc) > Decimal('0.01')
            or abs((b.juros or Decimal('0')) - alvo_juros) > Decimal('0.01')
            or abs((b.tarifas or Decimal('0')) - alvo_tar) > Decimal('0.01')
        )
        if not mudou:
            continue
        b.data_recebimento = car.data_recebimento
        b.valor_recebido = alvo_v
        b.desconto = alvo_desc
        b.juros = alvo_juros
        b.tarifas = alvo_tar
        b.save(update_fields=[
            'data_recebimento', 'valor_recebido', 'desconto', 'juros', 'tarifas',
            'data_atualizacao',
        ])
        n += 1
    return n


def importar_receitas(
    empresa,
    client: ContaAzulClient,
    *,
    data_de: date,
    data_ate: date,
    dry_run: bool = False,
    por_recebimento: bool = False,
    somente_recebidos: bool = False,
) -> dict:
    stats = {
        'criados': 0,
        'atualizados': 0,
        'erros': 0,
        'ignorados_nao_recebidos': 0,
        'ignorados_sem_data_recebimento': 0,
        'baixas_criadas': 0,
    }
    try:
        if por_recebimento:
            itens = buscar_receitas_recebidas_periodo(client, data_de, data_ate)
        else:
            params = _params_busca_receitas(data_de, data_ate, por_recebimento=False)
            itens = client.buscar_receitas(**params)
    except ContaAzulAPIError as exc:
        return {**stats, 'erro': str(exc)}

    return _importar_receitas_itens(
        empresa,
        client,
        itens,
        data_de=data_de,
        data_ate=data_ate,
        dry_run=dry_run,
        somente_recebidos=somente_recebidos,
    )


def importar_parcelas_receita_por_ids(
    empresa,
    client: ContaAzulClient,
    parcela_ids,
    *,
    data_de: date,
    data_ate: date,
    dry_run: bool = False,
) -> dict:
    """Importa parcelas pelo GET /parcelas/{id} (quando a busca por janela não as traz)."""
    cache_parcelas: dict[str, dict] = {}
    itens: list[dict] = []
    for raw_pid in parcela_ids:
        pid = str(raw_pid or '').strip()
        if not pid:
            continue
        item = _enriquecer_item_receita(client, {'id': pid}, cache_parcelas)
        if item:
            itens.append(_aplicar_campos_da_descricao(item))
    _renovar_conexao_db()
    return _importar_receitas_itens(
        empresa,
        client,
        itens,
        data_de=data_de,
        data_ate=data_ate,
        dry_run=dry_run,
        somente_recebidos=True,
    )


def _importar_receitas_itens(
    empresa,
    client: ContaAzulClient,
    itens: list[dict],
    *,
    data_de: date,
    data_ate: date,
    dry_run: bool = False,
    somente_recebidos: bool = False,
) -> dict:
    stats = {
        'criados': 0,
        'atualizados': 0,
        'erros': 0,
        'ignorados_nao_recebidos': 0,
        'ignorados_sem_data_recebimento': 0,
        'baixas_criadas': 0,
    }

    _renovar_conexao_db()

    if somente_recebidos:
        itens = sorted(
            itens,
            key=lambda it: (
                0 if _precisa_detalhe_parcela(it, data_de=data_de, data_ate=data_ate) else 1,
                0 if not _documento_receita_item(it) else 1,
            ),
        )
    limite_detalhe = len(itens) if somente_recebidos else LIMITE_DETALHE_PARCELA_SYNC

    cache_parcelas: dict[str, dict] = {}
    cache_cobranca: dict[str, Cobranca] = {}
    cache_categorias: dict[str, Categoria | None] = {}
    cache_contas: dict[str, ContaBancaria | None] = {}
    chamadas_detalhe = 0
    preparados: list[tuple[str, dict]] = []
    for item in itens:
        parcela_id = str(item.get('id') or item.get('id_parcela') or '').strip()
        if not parcela_id:
            stats['erros'] += 1
            continue
        if dry_run:
            stats['criados'] += 1
            continue
        item = _aplicar_campos_da_descricao(item)
        if _precisa_detalhe_parcela(item, data_de=data_de, data_ate=data_ate):
            if parcela_id not in cache_parcelas:
                if chamadas_detalhe < limite_detalhe:
                    chamadas_detalhe += 1
                    if chamadas_detalhe % 40 == 0:
                        _renovar_conexao_db()
                    item = _enriquecer_item_receita(client, item, cache_parcelas)
            else:
                item = _enriquecer_item_receita(client, item, cache_parcelas)
        status_local = _map_status_receita(item)
        data_pg = _data_recebimento_item(item)
        if somente_recebidos and status_local == 'pago' and not data_pg:
            if chamadas_detalhe < limite_detalhe and parcela_id not in cache_parcelas:
                chamadas_detalhe += 1
                if chamadas_detalhe % 40 == 0:
                    _renovar_conexao_db()
            item = _enriquecer_item_receita(client, item, cache_parcelas)
            status_local = _map_status_receita(item)
            data_pg = _data_recebimento_item(item)
        if somente_recebidos and status_local != 'pago':
            if _precisa_detalhe_parcela_recebimento_antecipado(
                item, data_de, data_ate,
            ) or _recebimento_antecipado_no_periodo(item, data_de, data_ate):
                if chamadas_detalhe < limite_detalhe:
                    if parcela_id not in cache_parcelas:
                        chamadas_detalhe += 1
                        if chamadas_detalhe % 40 == 0:
                            _renovar_conexao_db()
                    item = _enriquecer_item_receita(client, item, cache_parcelas)
                    status_local = _map_status_receita(item)
                    data_pg = _data_recebimento_item(item)
        if somente_recebidos and status_local != 'pago':
            stats['ignorados_nao_recebidos'] += 1
            continue
        cat_id = ''
        cats = item.get('categorias') or []
        if cats and isinstance(cats[0], dict):
            cat_id = str(cats[0].get('id') or '')
        valor = _parse_decimal(item.get('valor') or item.get('total') or item.get('valor_liquido'))
        comp_item = _composicao_valores_item(item)
        valor_pago = _valor_pago_item(item)
        if somente_recebidos and not data_pg:
            stats['ignorados_sem_data_recebimento'] += 1
            continue
        if somente_recebidos and data_pg and not (data_de <= data_pg <= data_ate):
            stats['ignorados_nao_recebidos'] += 1
            continue
        if cat_id not in cache_categorias:
            cache_categorias[cat_id] = _categoria_por_ca(empresa, cat_id)
        conta_ca_id = _id_conta_financeira_item(item)
        if conta_ca_id not in cache_contas:
            cache_contas[conta_ca_id] = _conta_por_ca(empresa, conta_ca_id)
        preparados.append((
            parcela_id,
            {
                'cliente': _nome_cliente_item(empresa, item),
                'data_vencimento': _parse_data(item.get('data_vencimento')) or data_de,
                'data_emissao': _parse_data(item.get('data_competencia')) or data_de,
                'valor_a_receber': valor,
                'valor_recebido': valor_pago if status_local == 'pago' else Decimal('0'),
                'desconto': comp_item['desconto'],
                'juros': comp_item['juros'] + comp_item['multa'],
                'tarifas': comp_item['tarifa'],
                'data_recebimento': data_pg,
                'status': status_local,
                'doc': _documento_receita_item(item),
                'autorizacao': _nsu_receita_item(item),
                'observacao': str(item.get('descricao') or item.get('observacao') or '')[:500],
                'categoria': cache_categorias[cat_id],
                'conta_banco': cache_contas[conta_ca_id],
                'forma_pagamento': _cobranca_de_item(item, cache_cobranca),
            },
        ))

    if preparados and not dry_run:
        _renovar_conexao_db()
        ids = [p[0] for p in preparados]
        existentes = {
            c.conta_azul_parcela_id: c
            for c in ContaAReceber.objects.filter(
                empresa=empresa,
                conta_azul_parcela_id__in=ids,
            ).select_related('nota')
        }
        from contasareceber.socio_sync import _autorizacao_da_nota

        for parcela_id, defaults in preparados:
            obj = existentes.get(parcela_id)
            if not obj:
                continue
            auth_new = (defaults.get('autorizacao') or '').strip()
            if auth_new:
                continue
            auth_old = (obj.autorizacao or '').strip()
            if auth_old:
                defaults['autorizacao'] = auth_old[:100]
            elif obj.nota_id and obj.nota:
                auth_nf = (_autorizacao_da_nota(obj.nota) or '').strip()
                if auth_nf:
                    defaults['autorizacao'] = auth_nf[:100]
        campos_update = (
            'cliente', 'data_vencimento', 'data_emissao', 'valor_a_receber',
            'valor_recebido', 'desconto', 'juros', 'tarifas',
            'data_recebimento', 'status', 'doc', 'autorizacao',
            'observacao', 'categoria', 'conta_banco', 'forma_pagamento',
        )
        criar: list[ContaAReceber] = []
        atualizar: list[ContaAReceber] = []
        for parcela_id, defaults in preparados:
            obj = existentes.get(parcela_id)
            if obj:
                for campo, val in defaults.items():
                    setattr(obj, campo, val)
                atualizar.append(obj)
            else:
                criar.append(ContaAReceber(
                    empresa=empresa,
                    conta_azul_parcela_id=parcela_id,
                    **defaults,
                ))
        try:
            if criar:
                ContaAReceber.objects.bulk_create(criar, batch_size=300)
                stats['criados'] += len(criar)
            if atualizar:
                ContaAReceber.objects.bulk_update(atualizar, campos_update, batch_size=300)
                stats['atualizados'] += len(atualizar)
        except IntegrityError:
            stats['erros'] += len(preparados)
        if criar or atualizar:
            cars_afetados = list(existentes.values()) + criar
            stats['baixas_criadas'] += _garantir_baixas_cars_pagos_importados(
                empresa, cars_afetados,
            )
            stats['baixas_sincronizadas'] = sincronizar_baixas_unicas_com_car(
                empresa, cars_afetados,
            )
        from fluxo_de_caixa.services.receita_regime_caixa import (
            deduplicar_baixas_receita_periodo,
            remover_baixas_cars_cancelados_periodo,
        )

        stats['baixas_canceladas_removidas'] = remover_baixas_cars_cancelados_periodo(
            empresa, data_de, data_ate,
        ).get('removidas', 0)
        ded = deduplicar_baixas_receita_periodo(empresa, data_de, data_ate)
        stats['baixas_duplicadas_removidas'] = ded.get('removidas', 0)
    if not dry_run and (preparados or itens):
        from contasareceber.nf_sync_discriminacao import alinhar_autorizacao_car_com_nf_empresa

        stats['car_nf_aut'] = alinhar_autorizacao_car_com_nf_empresa(
            empresa.pk,
            data_de=data_de,
            data_ate=data_ate,
        )
    if chamadas_detalhe >= limite_detalhe:
        stats['detalhes_limitados'] = chamadas_detalhe
    return stats


_MARCA_CAP_AUSENTE_CA = '[Cancelado: ausente no Conta Azul]'
_MARCA_REMOVIDO_TRANSFERENCIA_CA = '[Removido da despesa: transferência no Conta Azul]'


def _erro_parcela_nao_encontrada_ca(exc: ContaAzulAPIError) -> bool:
    texto = str(exc)
    return '→ 404' in texto or ' 404:' in texto or texto.strip().endswith('404')


def _cancelar_cap_ausente_conta_azul(cap: ContasaPagar) -> None:
    """Remove o título do fluxo de caixa (status cancelado, sem pagamento)."""
    cap.status = 'cancelado'
    cap.dtPag = None
    cap.valorPago = Decimal('0')
    obs = (cap.obs or '').strip()
    if _MARCA_CAP_AUSENTE_CA not in obs:
        cap.obs = f'{obs} {_MARCA_CAP_AUSENTE_CA}'.strip()[:250]


def _remover_cap_da_despesa_local(cap: ContasaPagar, *, marca: str) -> None:
    cap.status = 'cancelado'
    cap.dtPag = None
    cap.valorPago = Decimal('0')
    obs = (cap.obs or '').strip()
    if marca not in obs:
        cap.obs = f'{obs} {marca}'.strip()[:250]


def remover_cap_da_despesa_transferencia(cap: ContasaPagar) -> None:
    """Título deixou de ser despesa no CA (ex.: virou transferência) — some do fluxo de despesas."""
    _remover_cap_da_despesa_local(cap, marca=_MARCA_REMOVIDO_TRANSFERENCIA_CA)


def _transferencia_ca_corresponde_cap(
    client: ContaAzulClient,
    cap: ContasaPagar,
    data_de: date,
    data_ate: date,
) -> bool:
    """Heurística: mesma data e valor absoluto de uma transferência no período."""
    if not cap.dtPag:
        return False
    try:
        itens = client.buscar_transferencias(
            pagina=1,
            tamanho_pagina=100,
            data_de=data_de.isoformat(),
            data_ate=data_ate.isoformat(),
        )
    except ContaAzulAPIError:
        return False
    alvo = cap.valorPago or cap.valorDoc or Decimal('0')
    if alvo <= 0:
        return False
    desc_cap = (cap.descricao or '').upper()
    for item in itens:
        valor = abs(_parse_decimal(item.get('valor')))
        if valor != alvo:
            continue
        origem = item.get('origem') if isinstance(item.get('origem'), dict) else {}
        dia = _parse_data(
            item.get('data') or origem.get('data') or item.get('data_transferencia'),
        )
        if dia != cap.dtPag:
            continue
        desc_tr = str(item.get('descricao') or '').upper()
        if not desc_cap or not desc_tr:
            return True
        if desc_cap in desc_tr or desc_tr in desc_cap:
            return True
        for pedaco in desc_cap.split():
            if len(pedaco) >= 5 and pedaco in desc_tr:
                return True
    return False


def _parcela_existe_no_ca(client: ContaAzulClient, parcela_id: str) -> tuple[bool, str | None]:
    """Retorna (existe, erro_api). False + erro se falha diferente de 404."""
    pid = (parcela_id or '').strip()
    if not pid:
        return True, None
    try:
        detalhe = client.buscar_parcela_por_id(pid)
    except ContaAzulAPIError as exc:
        if _erro_parcela_nao_encontrada_ca(exc):
            return False, None
        return True, str(exc)
    return bool(detalhe), None


def cancelar_cap_se_ausente_conta_azul(
    empresa,
    cap: ContasaPagar,
    client: ContaAzulClient | None = None,
    *,
    forcar_local: bool = False,
) -> tuple[bool, str]:
    """
    Cancela CAP local se a parcela não existir mais no CA (ou forcar_local=True).
    Retorna (sucesso, mensagem).
    """
    if cap.empresa_id != empresa.pk:
        return False, 'CAP não pertence à empresa.'
    pid = (cap.conta_azul_parcela_id or '').strip()
    if not pid and not forcar_local:
        return False, 'CAP sem parcela Conta Azul; marque "Forçar" se for duplicata só no SF.'
    if pid and not forcar_local:
        if client is None:
            client = ContaAzulClient.para_empresa(empresa)
        existe, erro = _parcela_existe_no_ca(client, pid)
        if erro:
            return False, erro
        if existe:
            return False, 'A parcela ainda existe no Conta Azul; título não foi cancelado.'
    _cancelar_cap_ausente_conta_azul(cap)
    cap.save(update_fields=['status', 'dtPag', 'valorPago', 'obs'])
    return True, f'CAP #{cap.pk} cancelada no sistema (some do fluxo).'


def _aplicar_pagamento_cap_de_item_ca(cap: ContasaPagar, item: dict, data_ref: date) -> bool:
    """Atualiza dtPag/valorPago/status na CAP a partir do item/baixas do Conta Azul."""
    status_local = _map_status_despesa(item)
    valor = _parse_decimal(item.get('valor') or item.get('total'))
    valor_pago = _valor_pago_cap_item(item, status_local=status_local, valor_doc=valor)
    data_pg = _data_pagamento_item(item, data_ref)
    mudou_data = cap.dtPag != data_pg
    cap.dtPag = data_pg
    cap.valorPago = valor_pago
    cap.status = status_local
    return mudou_data


def atualizar_cap_conta_azul_por_parcela(
    empresa,
    cap: ContasaPagar,
    client: ContaAzulClient | None = None,
) -> dict:
    """Busca a parcela no CA e alinha data de pagamento (correções feitas no Conta Azul)."""
    pid = (cap.conta_azul_parcela_id or '').strip()
    out = {'ok': False, 'mudou_data': False, 'cancelada': False, 'dtPag': None, 'erro': ''}
    if not pid:
        out['erro'] = 'CAP sem conta_azul_parcela_id.'
        return out
    if cap.empresa_id != empresa.pk:
        out['erro'] = 'CAP não pertence à empresa.'
        return out
    if client is None:
        client = ContaAzulClient.para_empresa(empresa)
    ref = cap.dtPag or cap.dtvenc or timezone.now().date()
    cache: dict[str, dict] = {}
    existe, erro_api = _parcela_existe_no_ca(client, pid)
    if erro_api:
        out['erro'] = erro_api
        return out
    if not existe:
        if _transferencia_ca_corresponde_cap(client, cap, ref, ref):
            remover_cap_da_despesa_transferencia(cap)
        else:
            _cancelar_cap_ausente_conta_azul(cap)
        cap.save(update_fields=['status', 'dtPag', 'valorPago', 'obs'])
        out['ok'] = True
        out['cancelada'] = True
        return out
    item = _enriquecer_item_receita(client, {'id': pid}, cache)
    if not item:
        _cancelar_cap_ausente_conta_azul(cap)
        cap.save(update_fields=['status', 'dtPag', 'valorPago', 'obs'])
        out['ok'] = True
        out['cancelada'] = True
        return out
    mudou = _aplicar_pagamento_cap_de_item_ca(cap, item, ref)
    cap.save(update_fields=['dtPag', 'valorPago', 'status'])
    out['ok'] = True
    out['mudou_data'] = mudou
    out['dtPag'] = cap.dtPag.isoformat() if cap.dtPag else None
    return out


def _reconciliar_caps_despesa_stale_periodo(
    empresa,
    client: ContaAzulClient,
    data_de: date,
    data_ate: date,
    parcela_ids_na_busca: set[str],
) -> dict:
    """
    CAPs locais com dtPag no período que não voltaram na busca CA (data corrigida no CA).
    Consulta o detalhe da parcela e atualiza dtPag/valor.
    """
    stats = {
        'verificados': 0,
        'atualizados': 0,
        'datas_corrigidas': 0,
        'cancelados_ausentes_ca': 0,
        'erros': 0,
    }
    caps = (
        ContasaPagar.objects.filter(
            empresa=empresa,
            conta_azul_parcela_id__gt='',
            dtPag__gte=data_de,
            dtPag__lte=data_ate,
        )
        .exclude(conta_azul_parcela_id__in=parcela_ids_na_busca)
        .order_by('dtPag', 'id')[:LIMITE_RECONCILIAR_CAP_STALE]
    )
    cache_parcelas: dict[str, dict] = {}
    for cap in caps:
        stats['verificados'] += 1
        pid = cap.conta_azul_parcela_id.strip()
        existe, erro_api = _parcela_existe_no_ca(client, pid)
        if erro_api:
            stats['erros'] += 1
            continue
        if not existe:
            if _transferencia_ca_corresponde_cap(client, cap, data_de, data_ate):
                remover_cap_da_despesa_transferencia(cap)
            else:
                _cancelar_cap_ausente_conta_azul(cap)
            cap.save(update_fields=['status', 'dtPag', 'valorPago', 'obs'])
            stats['cancelados_ausentes_ca'] += 1
            continue
        item = _enriquecer_item_receita(client, {'id': pid}, cache_parcelas)
        if not item:
            _cancelar_cap_ausente_conta_azul(cap)
            cap.save(update_fields=['status', 'dtPag', 'valorPago', 'obs'])
            stats['cancelados_ausentes_ca'] += 1
            continue
        mudou_data = _aplicar_pagamento_cap_de_item_ca(cap, item, data_de)
        cap.save(update_fields=['dtPag', 'valorPago', 'status'])
        stats['atualizados'] += 1
        if mudou_data:
            stats['datas_corrigidas'] += 1
    return stats


def _params_busca_despesas(
    data_de: date,
    data_ate: date,
    *,
    por_pagamento: bool = False,
) -> dict:
    """Monta filtros da API CA. Por pagamento: vencimento obrigatório e limitado a 365 dias."""
    params: dict = {'pagina': 1, 'tamanho_pagina': 100}
    if por_pagamento:
        params['data_pagamento_de'] = data_de.isoformat()
        params['data_pagamento_ate'] = data_ate.isoformat()
        venc_de, venc_ate = _janela_vencimento_busca_com_pagamento(data_de, data_ate)
        params['data_vencimento_de'] = venc_de.isoformat()
        params['data_vencimento_ate'] = venc_ate.isoformat()
    else:
        params['data_vencimento_de'] = data_de.isoformat()
        params['data_vencimento_ate'] = data_ate.isoformat()
    return params


def importar_despesas(
    empresa,
    client: ContaAzulClient,
    *,
    data_de: date,
    data_ate: date,
    dry_run: bool = False,
    por_pagamento: bool = False,
    somente_pagos: bool = False,
) -> dict:
    stats = {'criados': 0, 'atualizados': 0, 'erros': 0, 'ignorados_nao_pagos': 0}
    cobranca_padrao = _cobranca_padrao()
    params = _params_busca_despesas(data_de, data_ate, por_pagamento=por_pagamento)
    try:
        itens = client.buscar_despesas(**params)
    except ContaAzulAPIError as exc:
        return {**stats, 'erro': str(exc)}

    # Baixas com desconto/juros só vêm no detalhe da parcela; priorizar títulos pagos.
    if somente_pagos:
        itens = sorted(
            itens,
            key=lambda it: (
                0 if _precisa_detalhe_parcela_despesa(it) else 1,
                0 if not _documento_despesa_item(it) else 1,
            ),
        )
    limite_detalhe = len(itens) if somente_pagos else LIMITE_DETALHE_PARCELA_SYNC

    categoria_fallback = Categoria.objects.filter(empresa=empresa, tipo='D').first()
    conta_fallback = ContaBancaria.objects.filter(empresa=empresa).first()
    cache_categorias: dict[str, Categoria | None] = {}
    cache_contas: dict[str, ContaBancaria | None] = {}
    cache_cobranca: dict[str, Cobranca] = {}
    cache_fornecedores: dict[str, Fornecedor | None] = {}
    cache_centros: dict[str, CentroCusto | None] = {}
    cache_parcelas: dict[str, dict] = {}
    chamadas_detalhe = 0
    preparados: list[tuple[str, dict]] = []

    for item in itens:
        parcela_id = str(item.get('id') or item.get('id_parcela') or '').strip()
        if not parcela_id:
            stats['erros'] += 1
            continue
        if dry_run:
            stats['criados'] += 1
            continue

        forn_key = ''
        forn_raw = item.get('fornecedor')
        if isinstance(forn_raw, dict):
            forn_key = str(forn_raw.get('id') or forn_raw.get('uuid') or '').strip()
        if not forn_key:
            forn_key = str(item.get('id_fornecedor') or item.get('fornecedor_id') or _nome_fornecedor_item(item)).strip()
        if forn_key not in cache_fornecedores:
            cache_fornecedores[forn_key] = _fornecedor_de_item(empresa, item)
        fornecedor = cache_fornecedores[forn_key]
        if not fornecedor:
            stats['erros'] += 1
            continue

        cat_id = ''
        cats = item.get('categorias') or []
        if cats and isinstance(cats[0], dict):
            cat_id = str(cats[0].get('id') or '')
        if cat_id not in cache_categorias:
            cache_categorias[cat_id] = _categoria_por_ca(empresa, cat_id)
        categoria = cache_categorias[cat_id] or categoria_fallback
        if not categoria:
            categoria = Categoria.objects.create(
                empresa=empresa,
                nome='Despesa Conta Azul',
                tipo='D',
                classificacao='CA',
                sintetico='A',
            )
            cache_categorias[cat_id] = categoria

        conta_ca_id = _id_conta_financeira_item(item)
        if conta_ca_id not in cache_contas:
            cache_contas[conta_ca_id] = _conta_por_ca(empresa, conta_ca_id)
        conta = cache_contas[conta_ca_id] or conta_fallback
        if not conta:
            stats['erros'] += 1
            continue

        item = _aplicar_campos_da_descricao(item)
        precisa_detalhe = (
            not _documento_despesa_item(item)
            or _precisa_detalhe_parcela_despesa(item)
        )
        if precisa_detalhe:
            if parcela_id not in cache_parcelas:
                if chamadas_detalhe < limite_detalhe:
                    chamadas_detalhe += 1
                    item = _enriquecer_item_receita(client, item, cache_parcelas)
            else:
                item = _enriquecer_item_receita(client, item, cache_parcelas)
        status_local = _map_status_despesa(item)
        if somente_pagos and status_local != 'pago':
            stats['ignorados_nao_pagos'] += 1
            continue
        valor = _parse_decimal(item.get('valor') or item.get('total'))
        composicao = _composicao_valores_item(item)
        valor_pago = _valor_pago_cap_item(item, status_local=status_local, valor_doc=valor)
        data_pg = _data_pagamento_item(item, data_de)
        if somente_pagos and not data_pg:
            stats['ignorados_nao_pagos'] += 1
            continue
        cobranca = _cobranca_de_item(item, cache_cobranca) or cobranca_padrao
        numdoc = _documento_despesa_item(item)
        centro_custo = _centro_custo_de_item(empresa, item, cache_centros)
        preparados.append((
            parcela_id,
            {
                'fornecedor': fornecedor,
                'descricao': str(item.get('descricao') or fornecedor.razao)[:100],
                'numdoc': numdoc[:15],
                'valorDoc': valor,
                'categoria': categoria,
                'centro_custo': centro_custo,
                'parcela': '1',
                'dtvenc': _parse_data(item.get('data_vencimento')) or data_de,
                'dtEmissao': _parse_data(item.get('data_competencia')) or data_de,
                'cobranca': cobranca,
                'conta_banco': conta,
                'dtPag': data_pg,
                'valorPago': valor_pago,
                'juros': composicao['juros'],
                'multa': composicao['multa'],
                'desconto': composicao['desconto'],
                'status': status_local,
                'obs': 'Importado Conta Azul',
                'nossonumero': '',
                'nsu': _nsu_receita_item(item)[:15],
            },
        ))

    if preparados and not dry_run:
        ids = [p[0] for p in preparados]
        existentes = {
            c.conta_azul_parcela_id: c
            for c in ContasaPagar.objects.filter(
                empresa=empresa,
                conta_azul_parcela_id__in=ids,
            )
        }
        campos_update = (
            'fornecedor', 'descricao', 'numdoc', 'valorDoc', 'categoria', 'centro_custo', 'parcela',
            'dtvenc', 'dtEmissao', 'cobranca', 'conta_banco', 'dtPag', 'valorPago',
            'juros', 'multa', 'desconto', 'status', 'obs', 'nossonumero', 'nsu',
        )
        criar: list[ContasaPagar] = []
        atualizar: list[ContasaPagar] = []
        for parcela_id, defaults in preparados:
            obj = existentes.get(parcela_id)
            if obj:
                for campo, val in defaults.items():
                    setattr(obj, campo, val)
                atualizar.append(obj)
            else:
                criar.append(ContasaPagar(
                    empresa=empresa,
                    conta_azul_parcela_id=parcela_id,
                    **defaults,
                ))
        try:
            if criar:
                ContasaPagar.objects.bulk_create(criar, batch_size=300)
                stats['criados'] += len(criar)
            if atualizar:
                ContasaPagar.objects.bulk_update(atualizar, campos_update, batch_size=300)
                stats['atualizados'] += len(atualizar)
        except IntegrityError:
            stats['erros'] += len(preparados)
    if por_pagamento and not dry_run:
        ids_busca = {p[0] for p in preparados}
        stats['reconciliacao_data_ca'] = _reconciliar_caps_despesa_stale_periodo(
            empresa, client, data_de, data_ate, ids_busca,
        )
    if chamadas_detalhe >= limite_detalhe:
        stats['detalhes_limitados'] = chamadas_detalhe
    return stats


def _id_conta_origem_transferencia(item: dict) -> str:
    origem = item.get('origem') if isinstance(item.get('origem'), dict) else {}
    conta_fin = origem.get('conta_financeira') if isinstance(origem.get('conta_financeira'), dict) else {}
    val = conta_fin.get('id')
    if val:
        return str(val).strip()
    conta_origem = item.get('conta_origem')
    if isinstance(conta_origem, dict) and conta_origem.get('id'):
        return str(conta_origem['id']).strip()
    if item.get('id_conta_origem'):
        return str(item['id_conta_origem']).strip()
    return ''


def importar_transferencias(
    empresa,
    client: ContaAzulClient,
    *,
    data_de: date,
    data_ate: date,
    dry_run: bool = False,
) -> dict:
    stats = {'criados': 0, 'atualizados': 0, 'erros': 0}
    params = {
        'pagina': 1,
        'tamanho_pagina': 100,
        'data_de': data_de.isoformat(),
        'data_ate': data_ate.isoformat(),
    }
    try:
        itens = client.buscar_transferencias(**params)
    except ContaAzulAPIError as exc:
        return {**stats, 'erro': str(exc)}
    cache_contas: dict[str, ContaBancaria | None] = {}
    for item in itens:
        ca_id = str(item.get('id') or '').strip()
        if not ca_id:
            stats['erros'] += 1
            continue
        if dry_run:
            stats['criados'] += 1
            continue
        origem = item.get('origem') if isinstance(item.get('origem'), dict) else {}
        id_conta = _id_conta_origem_transferencia(item)
        if id_conta not in cache_contas:
            cache_contas[id_conta] = _conta_por_ca(empresa, id_conta)
        conta_origem = cache_contas[id_conta]
        if not conta_origem:
            stats['erros'] += 1
            continue
        valor = _parse_decimal(item.get('valor'))
        dia = _parse_data(item.get('data') or origem.get('data') or item.get('data_transferencia')) or data_de
        desc = str(item.get('descricao') or 'Transferência Conta Azul')[:255]
        hash_unico = f'ca-transfer-{ca_id}'
        defaults = {
            'banco': conta_origem.banco,
            'data': dia,
            'historico': desc,
            'valor': -abs(valor),
            'origem': 'CONTA_AZUL',
            'hash_unico': hash_unico,
            'documento': ca_id[:60],
        }
        try:
            _, created = Lancamento.objects.update_or_create(
                empresa=empresa,
                conta=conta_origem,
                hash_unico=hash_unico,
                defaults=defaults,
            )
            stats['criados' if created else 'atualizados'] += 1
        except IntegrityError:
            stats['erros'] += 1
    return stats


def sincronizar_conta_azul(
    empresa,
    *,
    cadastros: bool = False,
    receitas: bool = False,
    despesas: bool = False,
    transferencias: bool = False,
    nfse_prestador: bool = False,
    vendas: bool = False,
    data_de: date | None = None,
    data_ate: date | None = None,
    numero_nfse: int | None = None,
    nfse_varredura_profunda: bool = False,
    dry_run: bool = False,
    receitas_por_recebimento: bool = True,
    receitas_somente_recebidos: bool = True,
    despesas_por_pagamento: bool = True,
    despesas_somente_pagos: bool = True,
) -> dict[str, Any]:
    def _rodar() -> dict[str, Any]:
        client = ContaAzulClient.para_empresa(empresa)
        resultado: dict[str, Any] = {}
        if cadastros:
            resultado['categorias'] = importar_categorias(empresa, client, dry_run=dry_run)
            resultado['centros_custo'] = importar_centros_custo(empresa, client, dry_run=dry_run)
            resultado['contas'] = importar_contas_financeiras(empresa, client, dry_run=dry_run)
            resultado['clientes'] = importar_clientes(empresa, client, dry_run=dry_run)
            resultado['fornecedores'] = importar_fornecedores(empresa, client, dry_run=dry_run)
            _renovar_conexao_db()
        if data_de and data_ate:
            if receitas:
                _renovar_conexao_db()
                resultado['receitas'] = importar_receitas(
                    empresa,
                    client,
                    data_de=data_de,
                    data_ate=data_ate,
                    dry_run=dry_run,
                    por_recebimento=receitas_por_recebimento,
                    somente_recebidos=receitas_somente_recebidos,
                )
            if despesas:
                resultado['despesas'] = importar_despesas(
                    empresa,
                    client,
                    data_de=data_de,
                    data_ate=data_ate,
                    dry_run=dry_run,
                    por_pagamento=despesas_por_pagamento,
                    somente_pagos=despesas_somente_pagos,
                )
            if transferencias:
                resultado['transferencias'] = importar_transferencias(
                    empresa, client, data_de=data_de, data_ate=data_ate, dry_run=dry_run,
                )
            if vendas:
                try:
                    resultado['vendas'] = importar_vendas_conta_azul(
                        empresa,
                        client,
                        data_de=data_de,
                        data_ate=data_ate,
                        dry_run=dry_run,
                    )
                except Exception as exc:
                    resultado['vendas'] = {
                        'criados': 0,
                        'atualizados': 0,
                        'erros': 1,
                        'erro': f'Vendas CA: {exc}',
                    }
            if nfse_prestador:
                resultado['nfse_prestador'] = importar_nfse_prestador_conta_azul(
                    empresa,
                    client,
                    data_de=data_de,
                    data_ate=data_ate,
                    dry_run=dry_run,
                    numero_nfse=numero_nfse,
                    varredura_profunda=nfse_varredura_profunda,
                )
            if vendas and not dry_run:
                try:
                    resultado['nfse_venda_cache'] = atualizar_nfse_com_vendas_importadas(
                        empresa,
                        data_de=data_de,
                        data_ate=data_ate,
                    )
                except Exception as exc:
                    resultado['nfse_venda_cache'] = {
                        'atualizadas': 0,
                        'ignoradas': 0,
                        'erro': str(exc),
                    }
        if not dry_run and data_de and data_ate and (receitas or nfse_prestador or vendas):
            from contasareceber.nf_sync_discriminacao import alinhar_autorizacao_car_com_nf_empresa

            resultado['car_nf_aut'] = alinhar_autorizacao_car_com_nf_empresa(
                empresa.pk,
                data_de=data_de,
                data_ate=data_ate,
            )
        cfg = getattr(empresa, 'conta_azul_config', None)
        if cfg and not dry_run:
            cfg.save(update_fields=['atualizado_em'])
        return resultado

    return _com_retry_sqlite(_rodar)


def mensagem_resultado_sync(resultado: dict[str, Any]) -> tuple[str, str]:
    """Retorna (nível Django messages, texto legível). nível: success | warning | error."""
    if not resultado:
        return 'warning', 'Nenhuma opção de sincronização foi selecionada.'

    erros: list[str] = []
    ok: list[str] = []
    for chave, stats in resultado.items():
        if not isinstance(stats, dict):
            continue
        if stats.get('erro'):
            erros.append(str(stats['erro']))
            continue
        criados = stats.get('criados', 0)
        atualizados = stats.get('atualizados', 0)
        erros_qtd = stats.get('erros', 0)
        rotulo = chave.replace('_', ' ')
        ok.append(f'{rotulo}: {criados} criados, {atualizados} atualizados')
        if stats.get('grupos'):
            ok[-1] += f', {stats["grupos"]} grupos'
        if stats.get('preservadas'):
            ok[-1] += f', {stats["preservadas"]} preservadas'
        if stats.get('saldos_atualizados'):
            ok[-1] += f', {stats["saldos_atualizados"]} saldos CA'
        if stats.get('saldos_erros'):
            ok[-1] += f', {stats["saldos_erros"]} saldos sem resposta'
        if erros_qtd:
            ok[-1] += f', {erros_qtd} ignorados'
        if stats.get('ignorados_nao_pagos'):
            ok[-1] += f', {stats["ignorados_nao_pagos"]} em aberto ignorados'
        if stats.get('ignorados_nao_recebidos'):
            ok[-1] += f', {stats["ignorados_nao_recebidos"]} em aberto ignorados'
        if stats.get('ignorados_status'):
            ok[-1] += f', {stats["ignorados_status"]} status ignorados'
        if stats.get('ignorados_sem_numero'):
            ok[-1] += f', {stats["ignorados_sem_numero"]} sem número'
        if stats.get('detalhes_limitados'):
            ok[-1] += f' (detalhe API limitado a {stats["detalhes_limitados"]} parcelas; rode de novo para completar NSU/cobrança)'
        if stats.get('vendas_sincronizadas'):
            ok[-1] += f', {stats["vendas_sincronizadas"]} enriquecidas com venda CA'
        if stats.get('canceladas_aplicadas'):
            ok[-1] += f', {stats["canceladas_aplicadas"]} canceladas (regra CA)'
        if stats.get('car_vinculados'):
            ok[-1] += f', {stats["car_vinculados"]} título(s) CAR vinculados pelo doc'
        if stats.get('numero_nao_encontrado'):
            ok[-1] += (
                f' — NFS-e nº {stats["numero_nao_encontrado"]} não retornou na API Conta Azul '
                f'(verifique se está emitida no CA; competência pode estar fora do período).'
            )
        if stats.get('busca_ampliada_interrompida'):
            motivo = stats.get('busca_motivo')
            if motivo == 'tempo':
                ok[-1] += (
                    ' (tempo limite na busca pelo número — marque «Busca profunda» '
                    'ou ajuste as datas de competência no formulário).'
                )
            else:
                ok[-1] += (
                    ' (busca pelo número interrompida — marque «Busca profunda» ou '
                    'informe datas mais próximas da competência no CA).'
                )
        if stats.get('detalhes_erro'):
            ok[-1] += f', {stats["detalhes_erro"]} vendas sem detalhe API'
        if chave == 'nfse_venda_cache' and stats.get('atualizadas') is not None:
            ok[-1] = f'NF atualizadas com cache de vendas: {stats["atualizadas"]}'

    erros_unicos = list(dict.fromkeys(erros))
    if erros_unicos and not ok:
        msg = erros_unicos[0] if len(erros_unicos) == 1 else '; '.join(erros_unicos)
        return 'error', msg
    if erros_unicos:
        return 'warning', f'Parcialmente sincronizado ({"; ".join(ok)}). Erros: {erros_unicos[0]}'
    return 'success', f'Sincronização concluída: {"; ".join(ok)}'


def mensagem_sync_para_usuario(resultado: dict[str, Any]) -> tuple[str, str]:
    """Mensagem amigável pós-sync (inclui dica quando NFS-e veio vazia da API)."""
    nivel, texto = mensagem_resultado_sync(resultado)
    nfse = resultado.get('nfse_prestador') if isinstance(resultado, dict) else None
    if isinstance(nfse, dict) and not nfse.get('erro'):
        criados = int(nfse.get('criados') or 0)
        atualizados = int(nfse.get('atualizados') or 0)
        if criados == 0 and atualizados == 0:
            extra = (
                ' Nenhuma NFS-e retornada pela API Conta Azul neste intervalo '
                '(filtro por competência). Confira as datas no ERP ou tente um período menor.'
            )
            if nivel == 'success':
                nivel = 'warning'
            texto = (texto or 'Importação concluída.') + extra
    return nivel, texto
