"""Enriquece NFS-e importada do Conta Azul com dados da venda (discriminação e pagamento)."""

from __future__ import annotations

from typing import Any

from cobranca.models import Cobranca
from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
from dashboard.conta_azul.caixa_acerto_venda import caixa_acerto_de_venda_ca
from dashboard.conta_azul.forma_pagamento_ca import _cobranca_de_item, _texto_forma_pagamento_item


def _corpo_venda(envelope: dict | None) -> dict:
    if not isinstance(envelope, dict):
        return {}
    venda = envelope.get('venda')
    if isinstance(venda, dict):
        return venda
    return envelope


def _texto_de_valor(raw: Any) -> str:
    if raw is None:
        return ''
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, (int, float)):
        return str(raw)
    if isinstance(raw, dict):
        for key in ('descricao', 'nome', 'texto', 'observacao', 'valor'):
            t = _texto_de_valor(raw.get(key))
            if t:
                return t
    if isinstance(raw, list):
        partes = [_texto_de_valor(x) for x in raw]
        partes = [p for p in partes if p]
        return '\n'.join(partes)
    return str(raw).strip()


def _item_pagamento_de_venda(envelope: dict | None) -> dict:
    """Monta dict compatível com _texto_forma_pagamento_item do sync financeiro."""
    if not isinstance(envelope, dict):
        return {}
    v = _corpo_venda(envelope)
    cp = v.get('condicao_pagamento')
    if isinstance(cp, dict):
        item = dict(cp)
        tipo = cp.get('tipo_pagamento')
        if tipo:
            item['metodo_pagamento'] = tipo
        if _texto_forma_pagamento_item(item):
            return item
    for bloco in (
        envelope.get('evento_financeiro'),
        v,
        envelope,
    ):
        if not isinstance(bloco, dict):
            continue
        item = dict(bloco)
        if _texto_forma_pagamento_item(item):
            return item
        for key in ('condicao_pagamento', 'condicao_pagamento_venda', 'pagamento'):
            val = bloco.get(key)
            if isinstance(val, dict):
                merged = {**item, **val}
                if val.get('tipo_pagamento'):
                    merged['metodo_pagamento'] = val['tipo_pagamento']
                if _texto_forma_pagamento_item(merged):
                    return merged
            elif val is not None and val != '':
                item['forma_pagamento'] = val
                if _texto_forma_pagamento_item(item):
                    return item
        parcelas = bloco.get('parcelas') or bloco.get('condicoes_pagamento')
        if isinstance(parcelas, list) and parcelas:
            p0 = parcelas[0] if isinstance(parcelas[0], dict) else {}
            merged = {**item, **p0}
            if _texto_forma_pagamento_item(merged):
                return merged
    return {}


def cobranca_de_venda_ca(
    envelope: dict | None,
    *,
    cache_cobranca: dict[str, Cobranca] | None = None,
) -> Cobranca | None:
    item = _item_pagamento_de_venda(envelope)
    if not item:
        return None
    return _cobranca_de_item(item, cache_cobranca)


def _valor_item_ca_br(val: Any) -> str:
    from decimal import Decimal

    try:
        d = Decimal(str(val))
        return f'{d:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
    except Exception:
        return str(val).strip()


def _linha_item_venda_ca(it: dict) -> str:
    for key in (
        'descricao_servico',
        'descricao_nfse',
        'discriminacao',
        'descricao_nota',
        'texto_discriminacao',
        'linha_discriminacao',
    ):
        t = _texto_de_valor(it.get(key))
        if t:
            return t
    serv = it.get('servico') if isinstance(it.get('servico'), dict) else {}
    for key in ('descricao_servico', 'descricao', 'nome'):
        t = _texto_de_valor(serv.get(key))
        if t:
            return t
    desc = _texto_de_valor(
        it.get('descricao')
        or it.get('nome')
        or serv.get('descricao')
        or serv.get('nome')
        or it.get('detalhes')
    )
    if not desc:
        return ''
    qtd = it.get('quantidade') or it.get('qtd') or 1
    try:
        q_f = float(qtd)
        q_str = str(int(q_f)) if q_f == int(q_f) else str(qtd)
    except (TypeError, ValueError):
        q_str = str(qtd)
    val = it.get('valor') or it.get('valor_total') or it.get('preco') or it.get('valor_unitario')
    if val is not None and str(val).strip():
        return f'{q_str} {desc}. {_valor_item_ca_br(val)}'
    return desc


def _discriminacao_de_itens_venda(itens_raw: Any) -> str:
    if not itens_raw:
        return ''
    if isinstance(itens_raw, dict):
        itens_raw = (
            itens_raw.get('itens')
            or itens_raw.get('items')
            or itens_raw.get('data')
            or []
        )
    if not isinstance(itens_raw, list):
        return ''
    linhas: list[str] = []
    for it in itens_raw:
        if not isinstance(it, dict):
            continue
        linha = _linha_item_venda_ca(it)
        if linha:
            linhas.append(linha)
    return '\n'.join(linhas).strip()


_MARCADORES_COMPLEMENTO_DISC = ('PAGAMENTO', 'PACIENTE', 'PARCERIA', 'CPF:', 'CPF ')


def _texto_eh_complemento_discriminacao(text: str) -> bool:
    up = (text or '').upper().replace('\r', ' ')
    return any(m in up for m in _MARCADORES_COMPLEMENTO_DISC)


def _linhas_discriminacao_unicas(*blocos: str) -> list[str]:
    vistas: set[str] = set()
    out: list[str] = []
    for bloco in blocos:
        for linha in (bloco or '').replace('\r\n', '\n').split('\n'):
            l = linha.strip()
            if not l:
                continue
            chave = l.upper()
            if chave in vistas:
                continue
            vistas.add(chave)
            out.append(l)
    return out


def mesclar_discriminacao_conta_azul(*partes: str) -> str:
    """
    Junta linhas de serviço (itens) com PACIENTE/PAGAMENTO/etc., como na tela NFS-e do CA.
    """
    blocos_servico: list[str] = []
    blocos_complemento: list[str] = []
    for parte in partes:
        p = (parte or '').strip()
        if not p:
            continue
        linhas = [l.strip() for l in p.replace('\r\n', '\n').split('\n') if l.strip()]
        if not linhas:
            continue
        if len(linhas) == 1:
            if _texto_eh_complemento_discriminacao(linhas[0]):
                blocos_complemento.append(linhas[0])
            else:
                blocos_servico.append(linhas[0])
            continue
        idx_comp = None
        for i, linha in enumerate(linhas):
            if _texto_eh_complemento_discriminacao(linha):
                idx_comp = i
                break
        if idx_comp is None:
            blocos_servico.append('\n'.join(linhas))
        else:
            if idx_comp > 0:
                blocos_servico.append('\n'.join(linhas[:idx_comp]))
            blocos_complemento.append('\n'.join(linhas[idx_comp:]))
    ordem = _linhas_discriminacao_unicas(
        '\n'.join(blocos_servico),
        '\n'.join(blocos_complemento),
    )
    return '\n'.join(ordem).strip()


def discriminacao_de_item_nfse_ca(item_nfse: dict | None) -> str:
    """Texto de discriminação quando a API da NFS-e do CA já traz descrição do serviço."""
    if not isinstance(item_nfse, dict):
        return ''
    partes: list[str] = []
    for key in (
        'discriminacao',
        'discriminacao_servico',
        'descricao_servico',
        'descricao',
        'informacao_complementar',
        'informacoes_complementares',
    ):
        t = _texto_de_valor(item_nfse.get(key))
        if t:
            partes.append(t)
    disc_itens = _discriminacao_de_itens_venda(
        item_nfse.get('servicos') or item_nfse.get('itens') or item_nfse.get('servico')
    )
    if disc_itens:
        partes.append(disc_itens)
    return mesclar_discriminacao_conta_azul(*partes)


def montar_discriminacao_venda_ca(envelope: dict | None, itens_payload: Any = None) -> str:
    if not isinstance(envelope, dict):
        return ''
    v = _corpo_venda(envelope)
    textos_obs: list[str] = []
    for fonte in (v, envelope):
        for key in (
            'observacoes',
            'observacao',
            'introducao',
            'informacao_complementar',
            'informacoes_complementares',
            'informacoes_adicionais',
            'texto_nota',
            'discriminacao',
            'descricao',
        ):
            t = _texto_de_valor(fonte.get(key))
            if t:
                textos_obs.append(t)
    disc_itens = _discriminacao_de_itens_venda(itens_payload)
    return mesclar_discriminacao_conta_azul(disc_itens, *textos_obs)


def _garantir_pagamento_na_discriminacao(disc: str, forma_txt: str) -> str:
    disc = (disc or '').strip()
    forma_txt = (forma_txt or '').strip()
    if not forma_txt:
        return disc
    if 'PAGAMENTO' in disc.upper():
        return disc
    if disc:
        return f'{disc}\nPAGAMENTO: {forma_txt}'
    return f'PAGAMENTO: {forma_txt}'


def buscar_venda_ca(
    client: ContaAzulClient,
    id_venda: str,
    cache: dict[str, dict],
) -> dict:
    vid = (id_venda or '').strip()
    if not vid:
        return {}
    if vid in cache:
        return cache[vid]
    try:
        data = client.buscar_venda_por_id(vid)
    except ContaAzulAPIError:
        data = {}
    cache[vid] = data if isinstance(data, dict) else {}
    return cache[vid]


def enriquecer_campos_nfse_com_venda_ca(
    client: ContaAzulClient,
    item_nfse: dict,
    campos: dict[str, Any],
    *,
    empresa_id: int,
    cache_vendas: dict[str, dict],
    cache_cobranca: dict[str, Cobranca] | None = None,
) -> dict[str, Any]:
    """
    Completa discriminação e forma de pagamento a partir da venda CA (id_venda na NFS-e).
    """
    id_venda = str(item_nfse.get('id_venda') or '').strip()
    if not id_venda:
        return campos

    envelope = buscar_venda_ca(client, id_venda, cache_vendas)
    if not envelope:
        return campos

    itens_payload: Any = None
    try:
        itens_payload = client.buscar_itens_venda(id_venda)
    except ContaAzulAPIError:
        itens_payload = None

    disc_venda = montar_discriminacao_venda_ca(envelope, itens_payload)
    disc_nfse = discriminacao_de_item_nfse_ca(item_nfse)
    disc = mesclar_discriminacao_conta_azul(disc_nfse, disc_venda)
    item_pg = _item_pagamento_de_venda(envelope)
    forma_txt = _texto_forma_pagamento_item(item_pg)
    if disc:
        campos['discriminacao'] = _garantir_pagamento_na_discriminacao(disc, forma_txt)
    elif forma_txt:
        base = (campos.get('discriminacao') or '').strip()
        campos['discriminacao'] = _garantir_pagamento_na_discriminacao(base, forma_txt)

    cob = cobranca_de_venda_ca(envelope, cache_cobranca=cache_cobranca)
    if cob is not None:
        campos['forma_pagamento'] = cob

    if empresa_id:
        caixa = caixa_acerto_de_venda_ca(empresa_id, envelope)
        if caixa:
            campos['caixa_acerto_sugerido'] = caixa

    cp = _corpo_venda(envelope).get('condicao_pagamento')
    if isinstance(cp, dict):
        nsu = str(cp.get('nsu') or '').strip()
        if nsu and not (campos.get('nsu') or '').strip():
            campos['nsu'] = nsu[:100]

    return campos
