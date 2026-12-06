"""Atualiza uma CAP local com a data de pagamento (e valor) da parcela no Conta Azul."""

from django.core.management.base import BaseCommand, CommandError

from contasapagar.models import ContasaPagar
from dashboard.conta_azul.client import ContaAzulAPIError
from dashboard.conta_azul.sync import atualizar_cap_conta_azul_por_parcela
from empresa.models import Empresa


class Command(BaseCommand):
    help = 'Rebusca parcela no Conta Azul e corrige dtPag/valorPago da conta a pagar local.'

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--cap-id', type=int, required=True, help='ID da ContasaPagar no sistema')

    def handle(self, *args, **options):
        empresa = Empresa.objects.filter(pk=options['empresa_id']).first()
        if not empresa:
            raise CommandError('Empresa não encontrada.')
        cap = ContasaPagar.objects.filter(pk=options['cap_id'], empresa=empresa).first()
        if not cap:
            raise CommandError('Conta a pagar não encontrada nesta empresa.')

        try:
            out = atualizar_cap_conta_azul_por_parcela(empresa, cap)
        except ContaAzulAPIError as exc:
            raise CommandError(str(exc)) from exc

        if not out['ok']:
            raise CommandError(out.get('erro') or 'Falha ao atualizar.')

        if out.get('cancelada'):
            self.stdout.write(self.style.SUCCESS(
                f"CAP #{cap.pk} cancelada no SF (parcela ausente no Conta Azul)."
            ))
            return

        msg = f"CAP #{cap.pk} atualizada. dtPag={out['dtPag'] or '—'}"
        if out['mudou_data']:
            self.stdout.write(self.style.SUCCESS(msg + ' (data alterada)'))
        else:
            self.stdout.write(self.style.SUCCESS(msg + ' (sem mudança na data)'))