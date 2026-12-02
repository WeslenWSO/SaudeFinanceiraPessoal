"""Compara totais do fluxo (jan) com Contas a Pagar e API Conta Azul."""

from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError

from contasapagar.models import ContasaPagar
from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
from dashboard.conta_azul.sync import (
    _item_financeiro_pago,
    _params_busca_despesas,
    _total_pago_liquido_item,
)
from empresa.models import Empresa
from fluxo_de_caixa.services.montar_fluxo_mensal import montar_linhas_planilha


def _valor_linha(linhas, nome: str, mes: int) -> Decimal:
    idx = mes - 1
    for lin in linhas:
        if lin.get('categoria') == nome and lin.get('nivel') in ('subtotal', 'total'):
            return lin['valores'][idx]
    return Decimal('0')


class Command(BaseCommand):
    help = 'Diagnóstico: fluxo vs CAP local vs API CA (mês de pagamento).'

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--ano', type=int, default=2026)
        parser.add_argument('--mes', type=int, default=1)

    def handle(self, *args, **options):
        empresa = Empresa.objects.filter(pk=options['empresa_id']).first()
        if not empresa:
            raise CommandError('Empresa não encontrada.')

        ano, mes = int(options['ano']), int(options['mes'])
        de = date(ano, mes, 1)
        if mes == 12:
            ate = date(ano, 12, 31)
        else:
            ate = date(ano, mes + 1, 1).fromordinal(date(ano, mes + 1, 1).toordinal() - 1)

        linhas = montar_linhas_planilha(empresa, ano)
        rec = _valor_linha(linhas, 'RECEITA', mes)
        desp = _valor_linha(linhas, 'DESPESAS', mes)
        inv = _valor_linha(linhas, 'INVESTIMENTO', mes)
        dl = _valor_linha(linhas, 'DISTRIBUIÇÃO DE LUCRO', mes)
        emp_ca = _valor_linha(linhas, 'EMPRÉSTIMOS (pagos — Conta Azul)', mes)
        total_saidas = _valor_linha(linhas, 'TOTAL SAÍDAS (D + I + L + E — pagas no mês)', mes)
        rg = _valor_linha(linhas, 'RESULTADO GERAL (Receita − total saídas)', mes)

        from django.db.models import Sum

        cap_total = ContasaPagar.objects.filter(
            empresa=empresa,
            conta_azul_parcela_id__gt='',
            status='pago',
            dtPag__gte=de,
            dtPag__lte=ate,
            valorPago__gt=0,
        ).aggregate(t=Sum('valorPago'))['t'] or Decimal('0')

        ca_total = Decimal('0')
        n_ca = 0
        try:
            client = ContaAzulClient.para_empresa(empresa)
            params = _params_busca_despesas(de, ate, por_pagamento=True)
            for it in client.buscar_despesas(**params):
                if not _item_financeiro_pago(it):
                    continue
                v = _total_pago_liquido_item(it)
                if v > 0:
                    ca_total += v
                    n_ca += 1
        except ContaAzulAPIError as exc:
            self.stderr.write(f'API CA: {exc}')

        self.stdout.write(f'Empresa {empresa.pk} — {mes:02d}/{ano}')
        self.stdout.write(f'  Fluxo RECEITA:           R$ {rec:,.2f}')
        self.stdout.write(f'  Fluxo DESPESAS (D):      R$ {desp:,.2f}')
        self.stdout.write(f'  Fluxo INVESTIMENTO (I):  R$ {inv:,.2f}')
        self.stdout.write(f'  Fluxo DIST. LUCRO (L):   R$ {dl:,.2f}')
        self.stdout.write(f'  Fluxo EMPRÉSTIMOS (E):   R$ {emp_ca:,.2f}')
        self.stdout.write(f'  Fluxo TOTAL SAÍDAS:      R$ {total_saidas:,.2f}')
        self.stdout.write(f'  Fluxo RESULTADO GERAL:   R$ {rg:,.2f}')
        self.stdout.write(f'  Conferência (R−saídas):  R$ {rec - total_saidas:,.2f}')
        self.stdout.write(f'  CAP local (todos tipos): R$ {cap_total:,.2f}')
        self.stdout.write(f'  API CA despesas pagas:   R$ {ca_total:,.2f} ({n_ca} títulos)')
        saidas_so_d = desp + inv + dl
        self.stdout.write(f'  Fluxo D+I+L (sem E CAP): R$ {saidas_so_d:,.2f}')
        self.stdout.write(f'  Dif. CA − TOTAL SAÍDAS:  R$ {ca_total - total_saidas:,.2f}')
        self.stdout.write(f'  Dif. CA − (D+I+L+E CAP): R$ {ca_total - (desp + inv + dl + emp_ca):,.2f}')
        self.stdout.write(f'  Dif. CA − |RG|:          R$ {ca_total - abs(rg):,.2f} (inclui receita ~R$ {rec:,.2f})')
        if ca_total and abs(ca_total - total_saidas) < Decimal('500'):
            self.stdout.write(
                self.style.WARNING(
                    '  → Diferença pequena: conferir títulos só no CA ou valorPago × total_pago na conferência por grupo.'
                )
            )