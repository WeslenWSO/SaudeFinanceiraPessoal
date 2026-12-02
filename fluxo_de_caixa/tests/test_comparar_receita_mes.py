from decimal import Decimal

from django.test import TestCase

from empresa.models import Empresa
from fluxo_de_caixa.services.comparar_receita_mes import montar_comparativo_receita


class CompararReceitaMesTest(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(razao='Teste LTDA', cnpj='00000000000100')

    def test_montar_comparativo_estrutura(self):
        out = montar_comparativo_receita(self.empresa, 2026)
        self.assertEqual(out['ano'], 2026)
        self.assertEqual(len(out['linhas']), 12)
        self.assertIn('fluxo_receita', out['linhas'][0])
        self.assertIn('car_fluxo', out['linhas'][0])
        self.assertIn('fat_total', out['linhas'][0])
        self.assertEqual(out['totais']['fluxo_receita'], sum(l['fluxo_receita'] for l in out['linhas']))

    def test_diferenca_mes(self):
        out = montar_comparativo_receita(self.empresa, 2026)
        lin = out['linhas'][0]
        self.assertEqual(lin['dif_fluxo_car'], lin['fluxo_receita'] - lin['car_fluxo'])
        self.assertEqual(lin['dif_fluxo_fat'], lin['fluxo_receita'] - lin['fat_total'])