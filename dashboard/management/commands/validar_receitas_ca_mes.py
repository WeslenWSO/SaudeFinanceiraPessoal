"""Valida totais jan: CA (API) × SF e aponta onde está a diferença."""

from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError

from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
from dashboard.conta_azul.conferencia_receitas import (
    _titulos_ca_recebidos,
    _titulos_sf_fluxo_recebidos,
    conferir_receitas_mes,
)
from dashboard.conta_azul.varredura_receitas import invalidar_cache_ca_recebidos
from dashboard.conta_azul.sync import _janelas_vencimento_busca_receitas_pagamento
from empresa.models import Empresa


class Command(BaseCommand):
    help = 'Detalha diferenças entre Conta Azul, SF parcelas e linha RECEITA do fluxo.'

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--ano', type=int, default=2026)
        parser.add_argument('--mes', type=int, default=1)
        parser.add_argument(
            '--referencia-ca',
            type=str,
            default='',
            help='Total do relatório Realizado no CA (ex.: 544544.07) para comparar.',
        )
        parser.add_argument(
            '--limpar-cache',
            action='store_true',
            help='Invalida cache da API antes de consultar.',
        )

    def handle(self, *args, **options):
        empresa = Empresa.objects.filter(pk=options['empresa_id']).first()
        if not empresa:
            raise CommandError('Empresa não encontrada.')

        ano, mes = int(options['ano']), int(options['mes'])
        data_de = date(ano, mes, 1)
        if mes == 12:
            data_ate = date(ano, 12, 31)
        else:
            data_ate = date(ano, mes + 1, 1).fromordinal(date(ano, mes + 1, 1).toordinal() - 1)

        if options['limpar_cache']:
            invalidar_cache_ca_recebidos(empresa, data_de, data_ate)

        try:
            r = conferir_receitas_mes(empresa, data_de=data_de, data_ate=data_ate)
        except ContaAzulAPIError as exc:
            raise CommandError(str(exc)) from exc

        ref = (options['referencia_ca'] or '').strip().replace(',', '.')
        ref_val = Decimal(ref) if ref else None

        self.stdout.write(self.style.MIGRATE_HEADING(f'Validação receitas {mes:02d}/{ano}'))
        self.stdout.write(f'  CA API — todos recebidos:     R$ {r["total_ca"]:>14,.2f}  ({r["n_titulos_ca"]} tít.)')
        self.stdout.write(f'  CA API — categoria tipo R:    R$ {r["total_ca_tipo_r"]:>14,.2f}  ({r["n_titulos_ca_tipo_r"]} tít.)')
        self.stdout.write(f'  CA fora tipo R:               R$ {r["total_ca_fora_tipo_r"]:>14,.2f}')
        self.stdout.write(f'  SF parcelas (fluxo, tipo R):  R$ {r["sf_tipo_r_apenas"]:>14,.2f}')
        self.stdout.write(f'  SF linha RECEITA:             R$ {r["fluxo_receita_linha"]:>14,.2f}')
        self.stdout.write('')
        self.stdout.write(f'  Δ CA tipo R − SF parcelas:    R$ {r["dif_ca_tipo_r_vs_sf_parcelas"]:>14,.2f}')
        self.stdout.write(f'      sem fluxo SF:             R$ {r["impacto_ca_sem_fluxo_tipo_r"]:>14,.2f}  ({r["n_ca_sem_fluxo"]} tít.)')
        self.stdout.write(f'      valor divergente:         R$ {r["impacto_valor_divergente"]:>14,.2f}')
        self.stdout.write(f'  Δ CA tipo R − linha RECEITA:  R$ {r["dif_ca_fluxo_receita"]:>14,.2f}')
        self.stdout.write(f'  Δ SF parcelas − linha:        R$ {r["dif_sf_parcelas_vs_fluxo"]:>14,.2f}')

        if ref_val is not None:
            self.stdout.write('')
            self.stdout.write(self.style.WARNING(f'  Referência relatório CA:    R$ {ref_val:>14,.2f}'))
            self.stdout.write(f'  Ref − CA todos (API):         R$ {ref_val - r["total_ca"]:>14,.2f}')
            self.stdout.write(f'  Ref − CA tipo R:              R$ {ref_val - r["total_ca_tipo_r"]:>14,.2f}')

        self.stdout.write('')
        self.stdout.write('  Janelas vencimento (busca dupla):')
        for i, (vd, va) in enumerate(
            _janelas_vencimento_busca_receitas_pagamento(data_de, data_ate), 1
        ):
            self.stdout.write(f'    {i}. {vd.isoformat()} .. {va.isoformat()}')
        self.stdout.write(
            f'  Pagamento: {data_de.isoformat()} .. {data_ate.isoformat()}'
        )

        try:
            client = ContaAzulClient.para_empresa(empresa)
            ca = _titulos_ca_recebidos(empresa, client, data_de, data_ate, usar_cache=False)
            sf = _titulos_sf_fluxo_recebidos(empresa, data_de, data_ate)
        except ContaAzulAPIError as exc:
            self.stderr.write(str(exc))
            return

        so_ca = [pid for pid, i in ca.items() if i.get('categoria_tipo') == 'R' and pid not in sf]
        if so_ca:
            self.stdout.write('')
            self.stdout.write(self.style.WARNING(f'Top CA tipo R sem SF ({len(so_ca)}):'))
            for pid in sorted(
                so_ca,
                key=lambda p: ca[p]['valor'],
                reverse=True,
            )[:15]:
                i = ca[pid]
                self.stdout.write(
                    f'  R$ {i["valor"]:>10,.2f}  {i.get("data_recebimento")}  '
                    f'{pid[:12]}…  {i["desc"][:50]}'
                )