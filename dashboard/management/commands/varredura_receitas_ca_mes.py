"""Varredura: reimporta receitas CA e corrige baixas para aproximar do fluxo."""

from datetime import date

from django.core.management.base import BaseCommand, CommandError

from dashboard.conta_azul.client import ContaAzulAPIError
from dashboard.conta_azul.varredura_receitas import varredura_receitas_mes
from empresa.models import Empresa


class Command(BaseCommand):
    help = 'Reimporta CAR (data recebimento) e corrige baixas — fecha diferença CA × fluxo.'

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--ano', type=int, default=2026)
        parser.add_argument('--mes', type=int, default=1)
        parser.add_argument('--sem-reimportar', action='store_true', help='Só correções locais (baixas).')
        parser.add_argument('--dry-run', action='store_true')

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
            r = varredura_receitas_mes(
                empresa,
                data_de=data_de,
                data_ate=data_ate,
                reimportar_ca=not options['sem_reimportar'],
                dry_run=options['dry_run'],
            )
        except ContaAzulAPIError as exc:
            raise CommandError(str(exc)) from exc

        if r.get('erro'):
            raise CommandError(r['erro'])

        if options['dry_run']:
            loc = r['locais'] or {}
            self.stdout.write(self.style.WARNING('Dry-run — nenhuma alteração gravada.'))
            self._print_locais(loc)
            return

        imp = r.get('import') or {}
        self.stdout.write(
            f"CAR importados: +{imp.get('criados', 0)}  atualizados: {imp.get('atualizados', 0)}  "
            f"erros: {imp.get('erros', 0)}"
        )
        self._print_locais(r.get('locais') or {})

        self.stdout.write('')
        if r.get('dif_antes') is not None:
            self.stdout.write(f'Dif. CA−fluxo ANTES:  R$ {r["dif_antes"]:,.2f}')
        if r.get('dif_depois') is not None:
            style = self.style.SUCCESS if abs(r['dif_depois'] or 0) < 1 else self.style.WARNING
            self.stdout.write(style(f'Dif. CA−fluxo DEPOIS: R$ {r["dif_depois"]:,.2f}'))

    def _print_locais(self, loc: dict) -> None:
        al = loc.get('alinhar') or {}
        rc = loc.get('reconciliar') or {}
        co = loc.get('consolidar') or {}
        eq = loc.get('equalizar') or {}
        self.stdout.write(
            f'Equalizados c/ CA: {eq.get("ajustados", 0)}  '
            f'bloqueados extrato: {eq.get("bloqueados_extrato", 0)}  '
            f'sem CAR local: {eq.get("sem_car_local", 0)}'
        )
        self.stdout.write(
            f'Baixas alinhadas: {al.get("ajustados", 0)}  '
            f'reconciliadas: {rc.get("ajustados", 0)}  '
            f'consolidadas (multi): {co.get("consolidados", 0)}  '
            f'ignoradas (extrato): {co.get("ignorados_extrato", 0)}'
        )