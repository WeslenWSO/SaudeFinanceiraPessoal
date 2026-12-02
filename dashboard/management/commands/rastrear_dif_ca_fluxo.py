"""Rastreia diferença Conta Azul × Fluxo TOTAL SAÍDAS (um mês)."""

from django.core.management.base import BaseCommand, CommandError

from dashboard.conta_azul.client import ContaAzulAPIError
from dashboard.conta_azul.rastrear_dif_fluxo import rastrear_dif_ca_fluxo_mes
from empresa.models import Empresa


class Command(BaseCommand):
    help = 'Lista lançamentos que explicam a diferença CA − Fluxo (TOTAL SAÍDAS).'

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--ano', type=int, default=2026)
        parser.add_argument('--mes', type=int, required=True)

    def handle(self, *args, **options):
        empresa = Empresa.objects.filter(pk=options['empresa_id']).first()
        if not empresa:
            raise CommandError('Empresa não encontrada.')

        ano, mes = int(options['ano']), int(options['mes'])
        try:
            r = rastrear_dif_ca_fluxo_mes(empresa, ano, mes)
        except ContaAzulAPIError as exc:
            raise CommandError(str(exc)) from exc

        if r.get('erro'):
            raise CommandError(r['erro'])

        self.stdout.write(
            self.style.MIGRATE_HEADING(f'Rastreio CA × Fluxo — {mes:02d}/{ano} — {empresa.razao}')
        )
        fl = r['fluxo']
        self.stdout.write(f"  Fluxo TOTAL SAÍDAS:     R$ {fl['total_saidas']:>12,.2f}")
        self.stdout.write(f"  API Conta Azul (pagas): R$ {r['total_ca']:>12,.2f}")
        self.stdout.write(
            self.style.WARNING(f"  Diferença (CA − Fluxo):  R$ {r['diferenca_alvo']:>12,.2f}")
        )
        self.stdout.write(
            f"  Conferência CAP×API:     R$ {r['diferenca_conferencia']:>12,.2f}  "
            f"({r['n_ca_titulos']} títulos CA, {r['n_sf_titulos']} CAP com id)"
        )
        self.stdout.write(
            f"  CAP no fluxo (D+I+L+E): R$ {r['soma_caps_fluxo']:>12,.2f}  "
            f"+ parcelas contrato R$ {r['soma_parcelas']:,.2f}  "
            f"(E no CAP R$ {r['emp_cap_tipo_e']:,.2f})"
        )

        if r['possiveis_fecham_alvo']:
            self.stdout.write(self.style.SUCCESS('\nCandidatos com impacto ≈ diferença total:'))
            for c in r['possiveis_fecham_alvo']:
                self._linha_candidato(c)

        self.stdout.write('\nMaiores impactos:')
        for c in r['proximos']:
            self._linha_candidato(c)

        if r['caps_sem_id_ca']:
            self.stdout.write(f"\nCAP sem ID Conta Azul ({len(r['caps_sem_id_ca'])}):")
            for row in r['caps_sem_id_ca'][:10]:
                self.stdout.write(
                    f"  CAP #{row['cap_id']}  {row['data']}  R$ {row['valor']:,.2f}  "
                    f"{row['grupo']}  {row['descricao']}"
                )

        if r['parcelas']:
            self.stdout.write('\nParcelas de empréstimo no fluxo (vencimento no mês):')
            for p in r['parcelas']:
                self.stdout.write(
                    f"  ctr {p['contrato']} parc {p['numero']}  {p['data']}  "
                    f"R$ {p['valor']:,.2f}  {p['banco']}"
                )

    def _linha_candidato(self, c):
        impacto = c.get('impacto') or 0
        tipo = c.get('tipo', '')
        pid = (c.get('parcela_id') or '')[:12]
        desc = (c.get('descricao') or '')[:50]
        extra = ''
        if c.get('valor_ca') is not None and c.get('valor_sf') is not None and tipo == 'valor_dif':
            extra = f" CA={c['valor_ca']:.2f} SF={c['valor_sf']:.2f}"
        elif c.get('valor_ca'):
            extra = f" CA={c['valor_ca']:.2f}"
        self.stdout.write(
            f"  [{tipo}] impacto R$ {impacto:>10,.2f}  {pid}  {c.get('grupo', '')[:30]}  "
            f"{desc}{extra}"
        )
        if c.get('dica'):
            self.stdout.write(f"           → {c['dica']}")