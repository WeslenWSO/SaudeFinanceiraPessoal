"""Compara CA × SF por categoria e importa receitas faltantes (data de recebimento)."""

from datetime import date

from django.core.management.base import BaseCommand, CommandError

from categoria.models import Categoria
from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
from dashboard.conta_azul.conferencia_receitas import (
    comparar_ca_sf_categoria_periodo,
    sincronizar_receitas_faltantes_categoria,
)
from empresa.models import Empresa


class Command(BaseCommand):
    help = (
        'Lista receitas faltantes do Conta Azul numa categoria/mês e importa a diferença '
        '(reimportação + parcelas por ID).'
    )

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--categoria-id', type=int, required=True)
        parser.add_argument('--ano', type=int, default=2026)
        parser.add_argument('--mes', type=int, default=1)
        parser.add_argument(
            '--somente-listar',
            action='store_true',
            help='Só compara; não importa.',
        )

    def handle(self, *args, **options):
        empresa = Empresa.objects.filter(pk=options['empresa_id']).first()
        if not empresa:
            raise CommandError('Empresa não encontrada.')
        categoria = Categoria.objects.filter(
            pk=options['categoria_id'],
            empresa=empresa,
        ).first()
        if not categoria:
            raise CommandError('Categoria não encontrada.')

        ano, mes = int(options['ano']), int(options['mes'])
        data_de = date(ano, mes, 1)
        if mes == 12:
            data_ate = date(ano, 12, 31)
        else:
            data_ate = date(ano, mes + 1, 1).fromordinal(date(ano, mes + 1, 1).toordinal() - 1)

        try:
            client = ContaAzulClient.para_empresa(empresa)
        except ContaAzulAPIError as exc:
            raise CommandError(str(exc)) from exc

        if options['somente_listar']:
            r = comparar_ca_sf_categoria_periodo(
                empresa, client, data_de, data_ate, categoria, usar_cache=False,
            )
        else:
            r = sincronizar_receitas_faltantes_categoria(
                empresa, client, data_de, data_ate, categoria,
            )['depois']

        self.stdout.write(f'Categoria: {categoria.classificacao} {categoria.nome}'.strip())
        self.stdout.write(f'Período: {data_de:%d/%m/%Y} — {data_ate:%d/%m/%Y}')
        self.stdout.write(f'CA:  R$ {r["total_ca"]:>12,.2f}')
        self.stdout.write(f'SF:  R$ {r["total_sf"]:>12,.2f}')
        self.stdout.write(f'Dif: R$ {r["diferenca"]:>12,.2f}  ({r["n_faltantes"]} título(s))')
        for row in r['faltantes']:
            dt = row['data_ca'].strftime('%d/%m/%Y') if row.get('data_ca') else '—'
            self.stdout.write(
                f'  {dt}  R$ {row["valor_ca"]:>10,.2f}  '
                f'{row["descricao"][:55]}'
            )
        if options['somente_listar'] and r['n_faltantes']:
            self.stdout.write(self.style.WARNING('Use sem --somente-listar para importar.'))