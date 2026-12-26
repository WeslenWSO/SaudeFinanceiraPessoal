"""Vincula exames do solicitante a NFSe (NotaFiscalServico) por nome do paciente."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache

from django.urls import reverse

from faturamento_medico.services.atualizar_faturamento_convenio import (
    _normalizar_texto,
    _similaridade,
)
from notasfiscais.models import NotaFiscalServico

JANELA_DIAS_ANTES_EXAME = 20
JANELA_DIAS_APOS_EXAME = 20
SIMILARIDADE_MIN_PACIENTE = 0.82

_RE_INICIO_PACIENTE = re.compile(
    r'(?:EXAME REALIZADO PELO\s+O?\s*PACIENTE|PACIENTE)\s*:',
    re.IGNORECASE,
)
_RE_FIM_PACIENTE = re.compile(
    r'PARCERIA\s*:|CPF\s*:|PAGAMENTO\s*:',
    re.IGNORECASE,
)


def _extrair_paciente_discriminacao(discriminacao) -> str:
    """
    Extrai o nome do paciente da discriminação da NFSe.
    Usa o trecho entre PACIENTE: (ou EXAME REALIZADO PELO PACIENTE:) e PARCERIA:.
    """
    if discriminacao is None:
        return ''
    if not isinstance(discriminacao, str):
        try:
            discriminacao = str(discriminacao)
        except Exception:
            return ''
    discriminacao = discriminacao.strip()
    if not discriminacao:
        return ''
    texto = re.sub(
        r'\s+',
        ' ',
        discriminacao.replace('\r\n', ' ').replace('\n', ' '),
    ).strip()
    inicio = _RE_INICIO_PACIENTE.search(texto)
    if not inicio:
        return ''
    resto = texto[inicio.end():]
    fim = _RE_FIM_PACIENTE.search(resto)
    if not fim:
        return ''
    nome = resto[:fim.start()].strip(' /-')
    nome = re.split(r'\s+CPF\s*:', nome, flags=re.I)[0].strip(' /-')
    return nome


def _discriminacao_texto(valor) -> str:
    if valor is None:
        return ''
    if isinstance(valor, str):
        return valor
    try:
        return str(valor)
    except Exception:
        return ''


@lru_cache(maxsize=8192)
def _nome_paciente_nota_cached(
    nota_pk: int,
    discriminacao: str,
    cliente: str,
    valor_liquido: str,
) -> str:
    """Cache por NFSe — evita reparse da discriminação na grade de faturamento."""
    from notasfiscais.discriminacao_nfse import discriminacao_valor_coerente

    cliente = (cliente or '').strip()
    valor_ref = None
    if valor_liquido:
        try:
            valor_ref = Decimal(valor_liquido)
        except Exception:
            valor_ref = None
    if not discriminacao_valor_coerente(discriminacao, valor_ref):
        return cliente
    paciente = _extrair_paciente_discriminacao(discriminacao)
    if paciente:
        return paciente
    return cliente


def _nome_paciente_nota(nota: NotaFiscalServico) -> str:
    """Nome do paciente na NF: discriminação coerente; senão tomador (cliente)."""
    cliente = (nota.cliente or '').strip()
    disc = _discriminacao_texto(nota.discriminacao)
    valor = nota.valor_liquido if nota.valor_liquido is not None else nota.valor_bruto
    valor_str = str(valor) if valor is not None else ''
    if nota.pk:
        return _nome_paciente_nota_cached(nota.pk, disc, cliente, valor_str)
    from notasfiscais.discriminacao_nfse import discriminacao_valor_coerente

    if not discriminacao_valor_coerente(disc, valor):
        return cliente
    paciente = _extrair_paciente_discriminacao(disc)
    if paciente:
        return paciente
    return cliente


@lru_cache(maxsize=16384)
def _perfil_nome(nome: str) -> tuple[str, Counter]:
    norm = _normalizar_texto(nome)
    return norm, Counter(norm)


def _nomes_similares(a: str, b: str) -> bool:
    """
    Mesmo resultado de `_similaridade(a, b) >= SIMILARIDADE_MIN_PACIENTE`, porém barato:
    descarta antes, pelo teto teórico do ratio (tamanho e letras em comum), os pares que
    não têm como atingir o mínimo.
    """
    na, letras_a = _perfil_nome(a)
    nb, letras_b = _perfil_nome(b)
    if not na or not nb:
        return False
    if na in nb or nb in na:
        return True
    soma = len(na) + len(nb)
    if 2.0 * min(len(na), len(nb)) / soma < SIMILARIDADE_MIN_PACIENTE:
        return False
    comuns = 0
    for letra, qtd in letras_a.items():
        outra = letras_b.get(letra, 0)
        comuns += qtd if qtd < outra else outra
    if 2.0 * comuns / soma < SIMILARIDADE_MIN_PACIENTE:
        return False
    return _similaridade(a, b) >= SIMILARIDADE_MIN_PACIENTE


def _nota_coincide_paciente(nota: NotaFiscalServico, nome_paciente: str) -> bool:
    if not (nome_paciente or '').strip() or nome_paciente == '-':
        return False
    cliente = (nota.cliente or '').strip()
    if cliente and _nomes_similares(nome_paciente, cliente):
        return True
    paciente_nota = _nome_paciente_nota(nota)
    if not paciente_nota:
        return False
    return _nomes_similares(nome_paciente, paciente_nota)


def _forma_pagamento_car_nota(nota: NotaFiscalServico) -> str:
    """Forma de pagamento do título (ex.: baixa Conta Azul / caixa), quando a NF está inconsistente."""
    from contasareceber.models import ContaAReceber

    valor = nota.valor_liquido if nota.valor_liquido is not None else nota.valor_bruto
    if valor is None or not nota.data_emissao or not nota.empresa_id:
        return ''
    cliente_nf = (nota.cliente or '').strip()
    qs = (
        ContaAReceber.objects.filter(
            empresa_id=nota.empresa_id,
            valor_a_receber=valor,
            data_emissao=nota.data_emissao,
        )
        .select_related('forma_pagamento', 'conta_banco')
        .order_by('-pk')
    )
    for car in qs:
        if cliente_nf and _similaridade(car.cliente or '', cliente_nf) < SIMILARIDADE_MIN_PACIENTE:
            continue
        if car.forma_pagamento_id and car.forma_pagamento:
            return (car.forma_pagamento.descricao or '').strip()
    return ''


def _forma_pagamento_nota(nota: NotaFiscalServico) -> str:
    from notasfiscais.discriminacao_nfse import discriminacao_valor_coerente

    valor_ref = nota.valor_liquido if nota.valor_liquido is not None else nota.valor_bruto
    if not discriminacao_valor_coerente(nota.discriminacao, valor_ref):
        forma_car = _forma_pagamento_car_nota(nota)
        if forma_car:
            return forma_car
        return '-'
    if nota.forma_pagamento_id and nota.forma_pagamento:
        return (nota.forma_pagamento.descricao or '').strip()
    return (nota.extract_payment_method_from_description() or '').strip()


def _rotulo_forma_pagamento_resumo(forma_canonica: str) -> str:
    f = (forma_canonica or '').strip().upper()
    if not f:
        return 'Outros'
    if 'DINHEIRO' in f:
        return 'Dinheiro'
    if 'PIX' in f:
        return 'PIX'
    if 'DEBIT' in f or 'DEBITO' in f or f == 'CD':
        return 'Cartão de débito'
    if 'CRED' in f or 'CREDITO' in f or f == 'CC':
        return 'Cartão de crédito'
    return (forma_canonica or '').strip().title()


def _formas_clausula_pagamento(discriminacao: str) -> list[str]:
    import re

    from notasfiscais.utils import _forma_canonica_token_pagamento, extrair_forma_pagamento

    if not discriminacao:
        return []
    m = re.search(r'pagamento\s*:\s*([^\n]+)', discriminacao, re.IGNORECASE)
    if not m:
        return []
    trecho = m.group(1).strip()
    for sep in ('PARCERIA:', 'CPF:', 'PACIENTE:'):
        idx = trecho.upper().find(sep)
        if idx > 0:
            trecho = trecho[:idx].strip()
    partes = re.split(r'\s+e\s+|\s*/\s*|\s+\+\s*', trecho, flags=re.IGNORECASE)
    formas: list[str] = []
    for parte in partes:
        forma = _forma_canonica_token_pagamento(parte.strip()) or extrair_forma_pagamento(parte)
        if forma and forma not in formas:
            formas.append(forma)
    return formas


def _valores_procedimentos_discriminacao(
    discriminacao: str,
    valor_nf: Decimal | None,
) -> list[Decimal]:
    import re

    from notasfiscais.utils import _PADRAO_VALOR_MONETARIO, _normalizar_valor_monetario_str

    if not discriminacao:
        return []
    head = discriminacao
    upper = head.upper()
    for sep in ('PACIENTE:', 'CPF:', 'PAGAMENTO:'):
        idx = upper.find(sep)
        if idx > 0:
            head = head[:idx]
    valores: list[Decimal] = []
    for match in _PADRAO_VALOR_MONETARIO.finditer(head):
        val = _normalizar_valor_monetario_str(match.group(1))
        if val is not None and val > 0:
            valores.append(val)
    if valor_nf is None or len(valores) < 2:
        return []
    if abs(sum(valores) - valor_nf) <= Decimal('0.05'):
        return valores
    return []


def pagamentos_detalhados_nota(nota: NotaFiscalServico) -> list[tuple[str, Decimal]]:
    """Pagamentos split na discriminação: [(rótulo resumo, valor), ...]."""
    from notasfiscais.utils import (
        extrair_pagamentos_mistos_discriminacao,
        extrair_todas_formas_na_discriminacao,
        extrair_valores_por_forma_da_discriminacao,
    )

    disc = _discriminacao_texto(nota.discriminacao)
    valor_ref = nota.valor_liquido if nota.valor_liquido is not None else nota.valor_bruto
    pares = extrair_pagamentos_mistos_discriminacao(disc)
    if len(pares) < 2:
        formas = extrair_todas_formas_na_discriminacao(disc)
        if len(formas) >= 2:
            pares = extrair_valores_por_forma_da_discriminacao(disc, formas)
    if len(pares) < 2:
        formas_pag = _formas_clausula_pagamento(disc)
        valores_proc = _valores_procedimentos_discriminacao(disc, valor_ref)
        if len(formas_pag) >= 2 and len(valores_proc) == len(formas_pag):
            pares = list(zip(formas_pag, valores_proc))
    if len(pares) < 2:
        return []
    valor_ref = nota.valor_liquido if nota.valor_liquido is not None else nota.valor_bruto
    if valor_ref is not None:
        total = sum(v for _, v in pares)
        if abs(total - valor_ref) > Decimal('0.05'):
            return []
    return [(_rotulo_forma_pagamento_resumo(f), v) for f, v in pares]


def forma_pagamento_exibicao_nota(nota: NotaFiscalServico) -> str:
    detalhes = pagamentos_detalhados_nota(nota)
    if detalhes:
        partes = [f"{rotulo} R$ {_valor_fmt_decimal(v)}" for rotulo, v in detalhes]
        return ' + '.join(partes)
    forma = _forma_pagamento_nota(nota)
    return forma or '-'


def _valor_fmt_decimal(valor: Decimal) -> str:
    return f'{valor:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')


def _valor_fmt_nota(nota: NotaFiscalServico) -> str:
    valor = nota.valor_liquido if nota.valor_liquido is not None else nota.valor_bruto
    if valor is None:
        return '-'
    return f'{valor:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')


def _decimal_para_json(valor):
    """Converte Decimal para float — json.dumps não serializa Decimal."""
    if valor is None:
        return None
    if isinstance(valor, Decimal):
        return float(valor)
    return valor


def _rotulo_tomador_paciente_nota(nota: NotaFiscalServico) -> str:
    """Texto na busca de vínculo: tomador (cliente) e paciente da discriminação quando confiável."""
    cliente = (nota.cliente or '').strip() or '-'
    from notasfiscais.discriminacao_nfse import discriminacao_valor_coerente

    valor = nota.valor_liquido if nota.valor_liquido is not None else nota.valor_bruto
    disc = _discriminacao_texto(nota.discriminacao)
    paciente_disc = ''
    if discriminacao_valor_coerente(disc, valor):
        paciente_disc = _extrair_paciente_discriminacao(disc)
    if paciente_disc and paciente_disc.upper() != cliente.upper():
        return f'{cliente} · Pac. {paciente_disc}'
    return cliente


def _forma_pagamento_nota_leve(nota: NotaFiscalServico) -> str:
    """Cadastro NF + discriminação — sem consultar Conta a Receber (export em massa)."""
    if nota.forma_pagamento_id and nota.forma_pagamento:
        desc = (nota.forma_pagamento.descricao or '').strip()
        if desc:
            return desc
    return (nota.extract_payment_method_from_description() or '').strip() or '-'


def forma_pagamento_exibicao_nota_leve(nota: NotaFiscalServico) -> str:
    """Forma(s) na discriminação ou cadastro — sem consultar títulos financeiros."""
    detalhes = pagamentos_detalhados_nota(nota)
    if detalhes:
        partes = [f"{rotulo} R$ {_valor_fmt_decimal(v)}" for rotulo, v in detalhes]
        return ' + '.join(partes)
    forma = _forma_pagamento_nota_leve(nota)
    return forma or '-'


def serializar_nota_linha_excel(nota: NotaFiscalServico, manual: bool = False) -> dict:
    """Mesmos dados úteis da grade, sem URL e sem buscas extras por linha."""
    forma = _forma_pagamento_nota_leve(nota)
    forma_exibicao = forma_pagamento_exibicao_nota_leve(nota)
    numero = (nota.numero_nota or '').strip() or f'#{nota.pk}'
    paciente_nota = _nome_paciente_nota(nota)
    valor_bruto = _decimal_para_json(nota.valor_bruto)
    valor_liquido = _decimal_para_json(nota.valor_liquido)
    disc = _discriminacao_texto(nota.discriminacao).strip()
    if len(disc) > 12000:
        disc = disc[:12000] + '…'
    return {
        'pk': nota.pk,
        'numero': numero,
        'forma_pagamento': forma or '-',
        'forma_pagamento_exibicao': forma_exibicao,
        'cliente': (nota.cliente or '').strip() or '-',
        'paciente_nota': paciente_nota or (nota.cliente or '').strip() or '-',
        'valor_fmt': _valor_fmt_nota(nota),
        'valor_bruto': valor_bruto,
        'valor_liquido': valor_liquido,
        'discriminacao': disc,
        'data_emissao_fmt': nota.data_emissao.strftime('%d/%m/%Y') if nota.data_emissao else '-',
        'manual': manual,
    }


def serializar_nota_linha(nota: NotaFiscalServico, manual: bool = False) -> dict:
    forma = _forma_pagamento_nota(nota)
    pagamentos = pagamentos_detalhados_nota(nota)
    forma_exibicao = forma_pagamento_exibicao_nota(nota)
    numero = (nota.numero_nota or '').strip() or f'#{nota.pk}'
    paciente_nota = _nome_paciente_nota(nota)
    valor_bruto = _decimal_para_json(nota.valor_bruto)
    valor_liquido = _decimal_para_json(nota.valor_liquido)
    return {
        'pk': nota.pk,
        'numero': numero,
        'url': reverse('notasfiscais:detail', args=[nota.pk]),
        'forma_pagamento': forma or '-',
        'forma_pagamento_exibicao': forma_exibicao,
        'pagamentos_detalhados': [
            {
                'rotulo': rotulo,
                'valor': _decimal_para_json(valor),
                'valor_fmt': _valor_fmt_decimal(valor),
            }
            for rotulo, valor in pagamentos
        ],
        'cliente': (nota.cliente or '').strip() or '-',
        'paciente_nota': paciente_nota or (nota.cliente or '').strip() or '-',
        'nome_exibicao_vinculo': _rotulo_tomador_paciente_nota(nota),
        'valor_fmt': _valor_fmt_nota(nota),
        'valor_bruto': valor_bruto,
        'valor_liquido': valor_liquido,
        'discriminacao': _discriminacao_texto(nota.discriminacao).strip(),
        'data_emissao_fmt': nota.data_emissao.strftime('%d/%m/%Y') if nota.data_emissao else '-',
        'manual': manual,
    }


def carregar_notas_por_data(
    empresa_id: int | None,
    data_inicio: date,
    data_fim: date,
    janela_antes: int = JANELA_DIAS_ANTES_EXAME,
    janela_apos: int = JANELA_DIAS_APOS_EXAME,
) -> dict[date, list[NotaFiscalServico]]:
    """Carrega NFSe indexadas por data_emissao (período ± janela em torno do exame)."""
    qs = NotaFiscalServico.objects.filter(
        data_emissao__gte=data_inicio - timedelta(days=janela_antes),
        data_emissao__lte=data_fim + timedelta(days=janela_apos),
        data_cancelamento__isnull=True,
    ).select_related('forma_pagamento')
    if empresa_id:
        qs = qs.filter(empresa_id=empresa_id)
    por_data: dict[date, list[NotaFiscalServico]] = defaultdict(list)
    for nota in qs.iterator(chunk_size=250):
        if nota.data_emissao:
            por_data[nota.data_emissao].append(nota)
    return por_data


def preparar_indice_vinculo_export(
    notas_por_data: dict[date, list[NotaFiscalServico]],
) -> list[tuple[date, NotaFiscalServico, str, str]]:
    """Pré-calcula paciente/cliente de cada NF — acelera exportação em massa."""
    indice: list[tuple[date, NotaFiscalServico, str, str]] = []
    for dia, notas in notas_por_data.items():
        for nota in notas:
            paciente = _nome_paciente_nota(nota)
            cliente = (nota.cliente or '').strip()
            indice.append((dia, nota, paciente, cliente))
    return indice


def _primeiro_token_nome(nome: str) -> str:
    partes = [p for p in re.split(r'\s+', (nome or '').strip()) if len(p) > 2]
    return partes[0].casefold() if partes else ''


def buscar_notas_paciente_indice(
    indice: list[tuple[date, NotaFiscalServico, str, str]],
    nome_paciente: str,
    data_exame: date | None,
    janela_antes: int = JANELA_DIAS_ANTES_EXAME,
    janela_apos: int = JANELA_DIAS_APOS_EXAME,
) -> list[NotaFiscalServico]:
    if not data_exame or not (nome_paciente or '').strip() or nome_paciente == '-':
        return []
    min_d = data_exame - timedelta(days=janela_antes)
    max_d = data_exame + timedelta(days=janela_apos)
    token = _primeiro_token_nome(nome_paciente)
    matches: list[NotaFiscalServico] = []
    for dia, nota, paciente_nota, cliente in indice:
        if dia < min_d or dia > max_d:
            continue
        if token:
            blob = f'{cliente} {paciente_nota}'.casefold()
            if token not in blob:
                continue
        if cliente and _similaridade(nome_paciente, cliente) >= SIMILARIDADE_MIN_PACIENTE:
            matches.append(nota)
            continue
        if paciente_nota and _similaridade(nome_paciente, paciente_nota) >= SIMILARIDADE_MIN_PACIENTE:
            matches.append(nota)
    matches.sort(key=lambda n: (abs((n.data_emissao - data_exame).days), n.numero_nota or ''))
    return matches


def buscar_notas_paciente(
    notas_por_data: dict[date, list[NotaFiscalServico]],
    nome_paciente: str,
    data_exame: date | None,
    janela_antes: int = JANELA_DIAS_ANTES_EXAME,
    janela_apos: int = JANELA_DIAS_APOS_EXAME,
) -> list[NotaFiscalServico]:
    """NFSe cujo tomador coincide com o paciente entre −janela_antes e +janela_apos do exame."""
    if not data_exame or not (nome_paciente or '').strip() or nome_paciente == '-':
        return []
    matches: list[NotaFiscalServico] = []
    for offset in range(-janela_antes, janela_apos + 1):
        dia = data_exame + timedelta(days=offset)
        for nota in notas_por_data.get(dia, []):
            if _nota_coincide_paciente(nota, nome_paciente):
                matches.append(nota)
    matches.sort(key=lambda n: (abs((n.data_emissao - data_exame).days), n.numero_nota or ''))
    return matches


def resolver_notas_faturamento_acerto(
    empresa_id: int | None,
    faturamento,
) -> list[dict]:
    """Mesma regra da grade do acerto de caixa (manual + busca por paciente)."""
    if not empresa_id or faturamento is None:
        return []
    data_exame = faturamento.data
    if not data_exame:
        return resolver_notas_linha({}, empresa_id, faturamento.nome or '', None, faturamento.nota_fiscal)
    notas_por_data = carregar_notas_por_data(empresa_id, data_exame, data_exame)
    return resolver_notas_linha(
        notas_por_data,
        empresa_id,
        faturamento.nome or '',
        data_exame,
        faturamento.nota_fiscal,
    )


def _serializar_nota_so_valor(nota: NotaFiscalServico, manual: bool = False) -> dict:
    return {
        'valor_liquido': _decimal_para_json(nota.valor_liquido),
        'valor_bruto': _decimal_para_json(nota.valor_bruto),
    }


def valor_nf_faturamento_grade(
    empresa_id: int | None,
    faturamento,
    notas_por_data: dict[date, list[NotaFiscalServico]],
) -> Decimal | None:
    """
    Valor das NFs do faturamento, com a mesma regra de resolver_notas_faturamento_acerto,
    usando notas já carregadas para o período inteiro (evita recarregar a cada linha).
    """
    if not empresa_id or faturamento is None:
        return None
    return valor_total_notas_serializadas(
        resolver_notas_linha(
            notas_por_data,
            empresa_id,
            faturamento.nome or '',
            faturamento.data or None,
            faturamento.nota_fiscal,
            serializar_fn=_serializar_nota_so_valor,
        )
    )


def valor_total_notas_serializadas(notas: list[dict]) -> Decimal | None:
    if not notas:
        return None
    total = Decimal('0')
    tem_valor = False
    for nota in notas:
        bruto = nota.get('valor_liquido')
        if bruto is None:
            bruto = nota.get('valor_bruto')
        if bruto is None:
            continue
        total += Decimal(str(bruto))
        tem_valor = True
    return total if tem_valor else None


def valor_nf_rateio_acerto_caixa(empresa_id: int | None, faturamento) -> tuple[Decimal | None, list[dict]]:
    """Total da(s) NFSe vinculada(s) à linha — base do rateio de pagamentos."""
    notas = resolver_notas_faturamento_acerto(empresa_id, faturamento)
    return valor_total_notas_serializadas(notas), notas


def parse_numeros_notas_salvas(raw: str | None) -> list[str]:
    """Números de NF gravados no faturamento (um ou vários, separados por vírgula)."""
    if not raw:
        return []
    partes = re.split(r'[,;|]+', str(raw).strip())
    vistos: set[str] = set()
    out: list[str] = []
    for parte in partes:
        num = parte.strip()
        if not num or num in vistos:
            continue
        vistos.add(num)
        out.append(num)
    return out


def notas_manuais_do_cache(
    cache: dict[str, NotaFiscalServico] | None,
    numeros_raw: str | None,
) -> list[NotaFiscalServico]:
    if not cache:
        return []
    numeros = parse_numeros_notas_salvas(numeros_raw)
    vistos_pk: set[int] = set()
    out: list[NotaFiscalServico] = []
    for num in numeros:
        nota = cache.get(num)
        if nota and nota.pk not in vistos_pk:
            vistos_pk.add(nota.pk)
            out.append(nota)
    return out


def carregar_cache_notas_manuais_export(empresa_id: int | None, qs) -> dict[str, NotaFiscalServico]:
    """Uma consulta para NFs citadas no campo nota_fiscal dos faturamentos (export Excel)."""
    if not empresa_id:
        return {}
    numeros: set[str] = set()
    for raw in qs.exclude(nota_fiscal__isnull=True).exclude(nota_fiscal='').values_list(
        'nota_fiscal',
        flat=True,
    ).iterator(chunk_size=500):
        numeros.update(parse_numeros_notas_salvas(raw))
    if not numeros:
        return {}
    limite = 4000
    lista = list(numeros)[:limite]
    cache: dict[str, NotaFiscalServico] = {}
    for nota in NotaFiscalServico.objects.filter(
        empresa_id=empresa_id,
        numero_nota__in=lista,
        data_cancelamento__isnull=True,
    ).select_related('forma_pagamento').iterator(chunk_size=500):
        num = (nota.numero_nota or '').strip()
        if num and num not in cache:
            cache[num] = nota
    return cache


def buscar_notas_manuais_salvas(
    empresa_id: int | None,
    numeros_raw: str | None,
) -> list[NotaFiscalServico]:
    numeros = parse_numeros_notas_salvas(numeros_raw)
    if not numeros or not empresa_id:
        return []
    vistos_pk: set[int] = set()
    out: list[NotaFiscalServico] = []
    for num in numeros:
        nota = buscar_nota_manual_salva(empresa_id, num)
        if nota and nota.pk not in vistos_pk:
            vistos_pk.add(nota.pk)
            out.append(nota)
    return out


def gravar_numeros_notas_faturamento(numeros: list[str]) -> str:
    limpos = []
    for num in numeros:
        s = (num or '').strip()
        if s and s not in limpos:
            limpos.append(s)
    return ','.join(limpos)[:50]


def buscar_nota_manual_salva(
    empresa_id: int | None,
    numero_nota: str | None,
) -> NotaFiscalServico | None:
    """Recupera NFSe previamente vinculada pelo número salvo no faturamento."""
    numero = (numero_nota or '').strip()
    if not numero or not empresa_id:
        return None
    return (
        NotaFiscalServico.objects.filter(
            empresa_id=empresa_id,
            numero_nota=numero,
            data_cancelamento__isnull=True,
        )
        .select_related('forma_pagamento')
        .first()
    )


def resolver_notas_linha(
    notas_por_data: dict[date, list[NotaFiscalServico]],
    empresa_id: int | None,
    nome_paciente: str,
    data_exame: date | None,
    numero_nota_salvo: str | None = None,
    *,
    serializar_fn=None,
    cache_manuais: dict[str, NotaFiscalServico] | None = None,
    indice_export: list[tuple[date, NotaFiscalServico, str, str]] | None = None,
) -> list[dict]:
    """Vínculo manual salvo tem prioridade; senão busca automática por paciente na NF."""
    ser = serializar_fn or serializar_nota_linha
    if cache_manuais is not None:
        notas_manuais = notas_manuais_do_cache(cache_manuais, numero_nota_salvo)
    else:
        notas_manuais = buscar_notas_manuais_salvas(empresa_id, numero_nota_salvo)
    if notas_manuais:
        return [ser(n, manual=True) for n in notas_manuais]
    if indice_export is not None:
        notas = buscar_notas_paciente_indice(indice_export, nome_paciente, data_exame)
    else:
        notas = buscar_notas_paciente(notas_por_data, nome_paciente, data_exame)
    if notas:
        return [ser(n, manual=False) for n in notas]
    return []


def _score_nota_vinculo(
    nota: NotaFiscalServico,
    nome_paciente: str,
    termo: str,
) -> float:
    """Pontua candidata: termo de busca ou nome do paciente (discriminação PACIENTE…PARCERIA)."""
    termo = (termo or '').strip()
    numero = (nota.numero_nota or '').strip()
    cliente = (nota.cliente or '').strip()
    paciente_nota = _nome_paciente_nota(nota)
    discriminacao = _discriminacao_texto(nota.discriminacao).strip()

    if termo:
        termo_upper = termo.upper()
        if termo in numero:
            return 1.0
        if paciente_nota and termo_upper in paciente_nota.upper():
            return 0.97
        if termo_upper in cliente.upper():
            return 0.95
        if termo_upper in discriminacao.upper():
            return 0.92
        if paciente_nota and _similaridade(termo, paciente_nota) >= 0.75:
            return max(0.88, _similaridade(termo, paciente_nota))
        sim_cliente = _similaridade(termo, cliente)
        if sim_cliente >= 0.75:
            return max(0.85, sim_cliente)
        sim_disc = _similaridade(termo, discriminacao)
        if sim_disc >= 0.75:
            return max(0.85, sim_disc)
        return 0.0

    if nome_paciente and nome_paciente != '-':
        if paciente_nota:
            sim = _similaridade(nome_paciente, paciente_nota)
            if sim >= SIMILARIDADE_MIN_PACIENTE:
                return sim
        if cliente:
            sim_cliente = _similaridade(nome_paciente, cliente)
            if sim_cliente >= SIMILARIDADE_MIN_PACIENTE:
                return sim_cliente * 0.9
    return 0.0


def buscar_notas_para_vinculo(
    empresa_id: int | None,
    nome_paciente: str,
    data_exame: date | None,
    termo: str = '',
    limite: int = 20,
) -> list[dict]:
    """Lista NFSe candidatas à vinculação manual (busca por nome, discriminação ou número)."""
    if not empresa_id:
        return []
    from django.db.models import Q

    qs = NotaFiscalServico.objects.filter(
        empresa_id=empresa_id,
        data_cancelamento__isnull=True,
    ).select_related('forma_pagamento')
    if data_exame:
        qs = qs.filter(
            data_emissao__gte=data_exame - timedelta(days=JANELA_DIAS_ANTES_EXAME),
            data_emissao__lte=data_exame + timedelta(days=JANELA_DIAS_APOS_EXAME),
        )
    termo = (termo or '').strip()
    if termo:
        qs = qs.filter(
            Q(numero_nota__icontains=termo)
            | Q(cliente__icontains=termo)
            | Q(discriminacao__icontains=termo)
        )
    candidatas: list[tuple[float, NotaFiscalServico]] = []
    limite_scan = 500 if not termo else max(limite * 5, 100)
    for nota in qs.order_by('-data_emissao')[:limite_scan]:
        score = _score_nota_vinculo(nota, nome_paciente, termo)
        if score > 0:
            candidatas.append((score, nota))
    candidatas.sort(key=lambda x: (-x[0], -(x[1].data_emissao.toordinal() if x[1].data_emissao else 0)))
    return [serializar_nota_linha(n, manual=False) for _, n in candidatas[:limite]]


def notas_linha_para_json(notas: list[dict]) -> str:
    """JSON leve para o modal (sem discriminação completa da NF)."""
    lite = [{k: v for k, v in n.items() if k != 'discriminacao'} for n in notas]
    return json.dumps(lite, ensure_ascii=False)
