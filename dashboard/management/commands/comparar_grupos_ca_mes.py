"""Compara despesas pagas CA × SF por grupo e opcionalmente reimporta o período."""

from datetime import date

from django.core.management.base import BaseCommand, CommandError

from dashboard.conta_azul.client import ContaAzulAPIError
from dashboard.conta_azul.conferencia_grupos import conferir_grupos_mes
from dashboard.conta_azul.sync import sincronizar_conta_azul
from empresa.models import Empresa


class Command(BaseCommand):
    help = 'Conferência grupo a grupo: Conta Azul vs Contas a Pagar (pagas no mês).'

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--ano', type=int, default=2026)
        parser.add_argument('--mes', type=int, default=1)
        parser.add_argument(
            '--sincronizar',
            action='store_true',
            help='Reimporta despesas (CAP) do período após a conferência',
        )
        parser.add_argument(
            '--cadastros',
            action='store_true',
            help='Com --sincronizar, também atualiza categorias/fornecedores',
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

        try:
            resultado = conferir_grupos_mes(empresa, data_de=data_de, data_ate=data_ate)
        except ContaAzulAPIError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write('')
        self.stdout.write(
            self.style.MIGRATE_HEADING(
                f'Conferência por grupo — {mes:02d}/{ano}  '
                f'({data_de:%d/%m/%Y} a {data_ate:%d/%m/%Y})'
            )
        )
        self.stdout.write(
            f'Total CA (pagas):  R$ {resultado["total_ca"]:>14,.2f}  '
            f'|  Total SF: R$ {resultado["total_sf"]:>14,.2f}  '
            f'|  Dif.: R$ {resultado["diferenca_total"]:>12,.2f}'
        )
        self.stdout.write('-' * 88)
        self.stdout.write(f'{"Grupo (chave)":<12} {"Conta Azul":>14} {"SF local":>14} {"Diferença":>14}')
        self.stdout.write('-' * 88)

        for lg in resultado['linhas']:
            if lg.total_ca == 0 and lg.total_sf == 0:
                continue
            dif = lg.diferenca
            style = self.style.WARNING if abs(dif) > 0.01 else self.style.SUCCESS
            rotulo = lg.rotulo[:42]
            self.stdout.write(
                f'{lg.chave:<12} {lg.total_ca:>14,.2f} {lg.total_sf:>14,.2f} '
                + style(f'{dif:>14,.2f}')
                + f'  {rotulo}'
            )
            for d in sorted(lg.so_ca, key=lambda x: x.valor_ca, reverse=True)[:5]:
                self.stdout.write(
                    f'  {"":12}   +CA R$ {d.valor_ca:>10,.2f}  {d.parcela_id[:8]}…  {d.descricao}'
                )
            for d in sorted(lg.valor_dif, key=lambda x: abs(x.valor_ca - x.valor_sf), reverse=True)[:3]:
                self.stdout.write(
                    f'  {"":12}   Δ R$ {(d.valor_ca - d.valor_sf):>10,.2f}  '
                    f'{d.parcela_id[:8]}… CA={d.valor_ca:.2f} SF={d.valor_sf:.2f}'
                )

        self.stdout.write('-' * 88)
        self.stdout.write(
            f'Títulos só no CA (faltam no SF): {resultado["titulos_so_ca"]}  '
            f'= R$ {resultado["valor_so_ca"]:,.2f}'
        )
        self.stdout.write(
            f'Títulos só no SF (extras):        {resultado["titulos_so_sf"]}  '
            f'= R$ {resultado["valor_so_sf"]:,.2f}'
        )

        if options['sincronizar']:
            self.stdout.write(self.style.MIGRATE_LABEL('Sincronizando despesas do período…'))
            stats = sincronizar_conta_azul(
                empresa,
                cadastros=options['cadastros'],
                receitas=False,
                despesas=True,
                data_de=data_de,
                data_ate=data_ate,
            )
            desp = stats.get('despesas') or {}
            self.stdout.write(
                self.style.SUCCESS(
                    f'CAP: {desp.get("criados", 0)} criados, '
                    f'{desp.get("atualizados", 0)} atualizados, '
                    f'{desp.get("erros", 0)} erros, '
                    f'{desp.get("ignorados_nao_pagos", 0)} ignorados.'
                )
            )
            resultado2 = conferir_grupos_mes(empresa, data_de=data_de, data_ate=data_ate)
            self.stdout.write(
                f'Após sync — Dif. total: R$ {resultado2["diferenca_total"]:,.2f}'
            )