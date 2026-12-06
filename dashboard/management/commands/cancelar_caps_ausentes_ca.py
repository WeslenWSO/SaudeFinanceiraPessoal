"""Cancela CAPs locais cuja parcela não existe mais no Conta Azul (período por dtPag)."""

from datetime import date

from django.core.management.base import BaseCommand, CommandError

from contasapagar.models import ContasaPagar
from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
from dashboard.conta_azul.sync import cancelar_cap_se_ausente_conta_azul
from empresa.models import Empresa


class Command(BaseCommand):
    help = 'Cancela contas a pagar pagas no período se a parcela sumiu do Conta Azul.'

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--de', dest='data_de', required=True, help='YYYY-MM-DD')
        parser.add_argument('--ate', dest='data_ate', required=True, help='YYYY-MM-DD')
        parser.add_argument('--descricao', help='Filtrar descrição (icontains)')
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        empresa = Empresa.objects.filter(pk=options['empresa_id']).first()
        if not empresa:
            raise CommandError('Empresa não encontrada.')
        try:
            data_de = date.fromisoformat(options['data_de'])
            data_ate = date.fromisoformat(options['data_ate'])
        except ValueError as exc:
            raise CommandError('Datas inválidas (use YYYY-MM-DD).') from exc

        qs = ContasaPagar.objects.filter(
            empresa=empresa,
            conta_azul_parcela_id__gt='',
            status='pago',
            dtPag__gte=data_de,
            dtPag__lte=data_ate,
        )
        filtro = (options.get('descricao') or '').strip()
        if filtro:
            qs = qs.filter(descricao__icontains=filtro)

        caps = list(qs.order_by('dtPag', 'id'))
        if not caps:
            self.stdout.write('Nenhuma CAP encontrada.')
            return

        try:
            client = ContaAzulClient.para_empresa(empresa)
        except ContaAzulAPIError as exc:
            raise CommandError(str(exc)) from exc

        canceladas = 0
        for cap in caps:
            if options['dry_run']:
                self.stdout.write(f'[dry-run] CAP #{cap.pk} {cap.descricao} dtPag={cap.dtPag}')
                continue
            ok, msg = cancelar_cap_se_ausente_conta_azul(empresa, cap, client=client)
            self.stdout.write(msg)
            if ok:
                canceladas += 1

        if not options['dry_run']:
            self.stdout.write(self.style.SUCCESS(f'Concluído: {canceladas} cancelada(s).'))