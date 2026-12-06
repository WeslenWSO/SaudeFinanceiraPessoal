"""Convênios (grupo 3.01): Conta Azul × fluxo SF — por categoria."""

from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError

from dashboard.conta_azul.client import ContaAzulAPIError
from dashboard.conta_azul.conferencia_receitas import conferir_convenios_grupo_mes
from empresa.models import Empresa


class Command(BaseCommand):
    help = 'Lista convênios com diferença entre Conta Azul e fluxo SF (data de recebimento).'

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--ano', type=int, default=2026)
        parser.add_argument('--mes', type=int, default=1)
        parser.add_argument('--grupo', default='3.01', help='Prefixo do grupo (padrão 3.01 convênios)')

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

        try:
            r = conferir_convenios_grupo_mes(
                empresa,
                data_de=data_de,
                data_ate=data_ate,
                grupo_prefixo=options['grupo'],
            )
        except ContaAzulAPIError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write('')
        self.stdout.write(
            self.style.MIGRATE_HEADING(
                f'Convênios grupo {r["grupo_prefixo"]} — {mes:02d}/{ano}  (recebimento no mês)'
            )
        )
        self.stdout.write(f'  Total CA:     R$ {r["total_ca"]:>14,.2f}')
        self.stdout.write(f'  Total SF:     R$ {r["total_sf"]:>14,.2f}')
        self.stdout.write(f'  Total fluxo:  R$ {r["total_fluxo"]:>14,.2f}')
        self.stdout.write(
            self.style.WARNING(f'  Dif. CA−fluxo: R$ {r["diferenca_ca_fluxo"]:>14,.2f}')
        )

        self.stdout.write('')
        self.stdout.write('-' * 96)
        self.stdout.write(f'{"Convênio / categoria":<42} {"CA":>12} {"Fluxo SF":>12} {"Dif.":>12}')
        self.stdout.write('-' * 96)

        for lg in r['linhas']:
            if lg.total_ca == 0 and lg.total_fluxo == 0:
                continue
            dif = lg.diferenca_ca_fluxo
            if abs(dif) <= Decimal('0.01'):
                continue
            style = self.style.WARNING
            self.stdout.write(
                f'{lg.rotulo[:42]:<42} {lg.total_ca:>12,.2f} {lg.total_fluxo:>12,.2f} '
                + style(f'{dif:>12,.2f}')
            )
            for d in sorted(lg.titulos_so_ca, key=lambda x: x.valor_ca, reverse=True)[:2]:
                self.stdout.write(f'  {"":42}   só CA R$ {d.valor_ca:,.2f}  {d.descricao[:40]}')
            for d in sorted(lg.valor_dif, key=lambda x: abs(x.valor_ca - x.valor_sf), reverse=True)[:2]:
                self.stdout.write(
                    f'  {"":42}   Δ parcela R$ {(d.valor_ca - d.valor_sf):,.2f}  {d.descricao[:40]}'
                )

        if not r['com_diferenca']:
            self.stdout.write(self.style.SUCCESS('Nenhuma diferença por convênio (CA × fluxo).'))
        else:
            self.stdout.write('')
            self.stdout.write(self.style.MIGRATE_LABEL('Maiores diferenças:'))
            for lg in r['com_diferenca'][:8]:
                self.stdout.write(
                    f'  {lg.rotulo[:40]:<40} CA {lg.total_ca:>12,.2f}  '
                    f'fluxo {lg.total_fluxo:>12,.2f}  Δ {lg.diferenca_ca_fluxo:>10,.2f}'
                )