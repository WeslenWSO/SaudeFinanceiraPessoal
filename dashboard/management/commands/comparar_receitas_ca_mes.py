"""Conferência receitas: Conta Azul (data recebimento) × fluxo SF; reimportação opcional."""

from datetime import date

from django.core.management.base import BaseCommand, CommandError

from dashboard.conta_azul.client import ContaAzulAPIError
from dashboard.conta_azul.conferencia_receitas import (
    alinhar_baixas_fluxo_car_ca,
    conferir_receitas_mes,
)
from dashboard.conta_azul.sync import sincronizar_conta_azul
from empresa.models import Empresa


class Command(BaseCommand):
    help = (
        'Compara receitas recebidas no mês (API CA × SF/fluxo). '
        'Use --sincronizar para reimportar CAR por data de recebimento.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--ano', type=int, default=2026)
        parser.add_argument('--mes', type=int, default=1)
        parser.add_argument(
            '--sincronizar',
            action='store_true',
            help='Reimporta receitas do CA (filtro data de recebimento / pagamento).',
        )
        parser.add_argument(
            '--alinhar-baixas',
            action='store_true',
            help='Após sincronizar, ajusta baixa única quando CAR está no mês e baixa em outro.',
        )
        parser.add_argument(
            '--cadastros',
            action='store_true',
            help='Com --sincronizar, também atualiza categorias/clientes.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Com --alinhar-baixas, só lista o que seria alterado.',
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

        if options['sincronizar']:
            self.stdout.write(self.style.MIGRATE_LABEL('Sincronizando receitas (por data de recebimento)…'))
            try:
                stats = sincronizar_conta_azul(
                    empresa,
                    cadastros=options['cadastros'],
                    receitas=True,
                    despesas=False,
                    data_de=data_de,
                    data_ate=data_ate,
                    receitas_por_recebimento=True,
                    receitas_somente_recebidos=True,
                )
            except ContaAzulAPIError as exc:
                raise CommandError(str(exc)) from exc
            rec = stats.get('receitas') or {}
            self.stdout.write(
                self.style.SUCCESS(
                    f'CAR: {rec.get("criados", 0)} criados, '
                    f'{rec.get("atualizados", 0)} atualizados, '
                    f'{rec.get("erros", 0)} erros, '
                    f'{rec.get("ignorados_nao_recebidos", 0)} ignorados (não recebidos).'
                )
            )
            if options['alinhar_baixas']:
                al = alinhar_baixas_fluxo_car_ca(
                    empresa,
                    data_de,
                    data_ate,
                    dry_run=options['dry_run'],
                )
                self.stdout.write(
                    f'Baixas — candidatos: {al["candidatos"]}, '
                    f'ajustados: {al["ajustados"]}, '
                    f'multi-baixa ignorados: {al["ignorados_multi_baixa"]}'
                )
                for d in al['detalhes'][:15]:
                    self.stdout.write(
                        f'  CAR #{d["car_id"]} baixa #{d["baixa_id"]}: '
                        f'{d["de_data"]} → {d["para_data"]}  R$ {d["valor"]:,.2f}'
                    )

        try:
            resultado = conferir_receitas_mes(empresa, data_de=data_de, data_ate=data_ate)
        except ContaAzulAPIError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write('')
        self.stdout.write(
            self.style.MIGRATE_HEADING(
                f'Receitas por data de recebimento — {mes:02d}/{ano}  '
                f'({data_de:%d/%m/%Y} a {data_ate:%d/%m/%Y})'
            )
        )
        self.stdout.write(f'  API Conta Azul (recebidos):     R$ {resultado["total_ca"]:>14,.2f}')
        self.stdout.write(f'  SF parcelas (regra do fluxo):   R$ {resultado["total_sf"]:>14,.2f}')
        self.stdout.write(f'  Linha RECEITA do fluxo:         R$ {resultado["fluxo_receita_linha"]:>14,.2f}')
        self.stdout.write(
            self.style.WARNING(
                f'  Dif. CA − fluxo RECEITA:        R$ {resultado["dif_ca_fluxo_receita"]:>14,.2f}'
            )
        )
        self.stdout.write(f'  Dif. CA − SF parcelas:          R$ {resultado["diferenca_total"]:>14,.2f}')
        if resultado['sf_fora_tipo_r']:
            self.stdout.write(
                f'  SF recebido fora categoria R:   R$ {resultado["sf_fora_tipo_r"]:>14,.2f} '
                '(não entra na linha RECEITA)'
            )
        des = resultado['cars_baixa_desalinhada']
        if des:
            self.stdout.write(
                self.style.WARNING(
                    f'\n{len(des)} título(s) com data_recebimento no mês '
                    f'mas baixa em outro (impacto baixa única ≈ R$ {resultado["impacto_baixa_unica"]:,.2f})'
                )
            )
            for row in des[:10]:
                datas = ', '.join(d.isoformat() for d in row['datas_baixa'][:3])
                self.stdout.write(
                    f'  CAR #{row["car_id"]}  R$ {row["valor_car"]:,.2f}  '
                    f'receb. {row["data_recebimento_car"]}  baixa(s): {datas}  {row["cliente"]}'
                )
            if not options['alinhar_baixas']:
                self.stdout.write('  → Rode com --sincronizar --alinhar-baixas para corrigir baixa única.')

        self.stdout.write('')
        self.stdout.write('-' * 88)
        self.stdout.write(f'{"Grupo":<12} {"Conta Azul":>14} {"SF fluxo":>14} {"Diferença":>14}')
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
            for d in sorted(lg.so_ca, key=lambda x: x.valor_ca, reverse=True)[:3]:
                self.stdout.write(
                    f'  {"":12}   +CA R$ {d.valor_ca:>10,.2f}  {d.parcela_id[:8]}…  {d.descricao}'
                )
            for d in sorted(lg.valor_dif, key=lambda x: abs(x.valor_ca - x.valor_sf), reverse=True)[:2]:
                self.stdout.write(
                    f'  {"":12}   Δ R$ {(d.valor_ca - d.valor_sf):>10,.2f}  '
                    f'{d.parcela_id[:8]}… CA={d.valor_ca:.2f} SF={d.valor_sf:.2f}'
                )