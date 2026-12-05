"""Coerência entre discriminação da NFS-e e valor da nota."""

from __future__ import annotations

import re
from decimal import Decimal

from notasfiscais.utils import _PADRAO_VALOR_MONETARIO, _normalizar_valor_monetario_str

_EPS = Decimal('0.05')

_RE_RESUMO_PLACEHOLDER_CA = re.compile(
    r'^\s*RPS\s+\S+\s*[—–-]\s*Venda\s+\S+\s*[—–-]\s*CNAE\s+\S+\s*$',
    re.IGNORECASE,
)


def discriminacao_e_resumo_placeholder_ca(discriminacao: str | None) -> bool:
    """Texto gerado só com metadados da listagem NFS-e Conta Azul (sem serviço/paciente)."""
    if not (discriminacao or '').strip():
        return False
    return bool(_RE_RESUMO_PLACEHOLDER_CA.match((discriminacao or '').strip()))


def _valores_procedimentos_no_cabecalho(discriminacao: str) -> list[Decimal]:
    if not discriminacao:
        return []
    head = discriminacao
    upper = head.upper()
    for sep in ('PACIENTE:', 'CPF:', 'PAGAMENTO:', 'EXAME REALIZADO'):
        idx = upper.find(sep)
        if idx > 0:
            head = head[:idx]
    valores: list[Decimal] = []
    for match in _PADRAO_VALOR_MONETARIO.finditer(head):
        val = _normalizar_valor_monetario_str(match.group(1))
        if val is not None and val > 0:
            valores.append(val)
    return valores


def discriminacao_valor_coerente(
    discriminacao: str | None,
    valor_nf: Decimal | None,
) -> bool:
    """
    False quando a discriminação traz valores de procedimento que não batem com o total da NF
    (ex.: XML de outra nota reaproveitado no mesmo número).
    """
    if not (discriminacao or '').strip() or valor_nf is None:
        return True
    valor_nf = Decimal(str(valor_nf))
    if valor_nf <= 0:
        return True
    valores = _valores_procedimentos_no_cabecalho(discriminacao)
    if not valores:
        return True
    total = sum(valores)
    if len(valores) == 1:
        return abs(valores[0] - valor_nf) <= _EPS
    return abs(total - valor_nf) <= _EPS


def _primeira_linha_servico_discriminacao(discriminacao: str) -> str:
    """Linha de procedimento antes de PACIENTE/PAGAMENTO (cabeçalho da NFS-e)."""
    for linha in (discriminacao or '').replace('\r\n', '\n').split('\n'):
        l = linha.strip()
        if not l:
            continue
        up = l.upper()
        if up.startswith('PACIENTE:') or 'PAGAMENTO:' in up or up.startswith('PARCERIA:'):
            continue
        if 'PACIENTE:' in up and ' / ' in up:
            continue
        return l
    return ''


def discriminacao_ca_deve_atualizar(atual: str | None, nova: str | None) -> bool:
    """
    True quando a discriminação vinda do CA é mais completa (ex.: falta linha do exame na nota local).
    """
    atual = (atual or '').strip()
    nova = (nova or '').strip()
    if not nova:
        return False
    if not atual:
        return True
    if atual == nova:
        return False
    if nova in atual:
        return False
    if atual in nova:
        return True
    serv_atual = _primeira_linha_servico_discriminacao(atual)
    serv_nova = _primeira_linha_servico_discriminacao(nova)
    if serv_nova and not serv_atual:
        return True
    linhas_a = [l for l in atual.splitlines() if l.strip()]
    linhas_n = [l for l in nova.splitlines() if l.strip()]
    return len(linhas_n) > len(linhas_a)


def extrair_id_venda_conta_azul(observacoes: str | None) -> str:
    if not observacoes:
        return ''
    m = re.search(r'id_venda:\s*(\S+)', observacoes, re.IGNORECASE)
    return (m.group(1).strip() if m else '')
