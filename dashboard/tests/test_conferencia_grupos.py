from decimal import Decimal

from django.test import SimpleTestCase

from dashboard.conta_azul.conferencia_grupos import _prefixo_grupo


class ConferenciaGruposTest(SimpleTestCase):
    def test_prefixo_grupo_plano_contas(self):
        self.assertEqual(_prefixo_grupo('4.01 IMPOSTOS SOBRE SERVIÇOS'), '4.01')
        self.assertEqual(_prefixo_grupo('5.02 EMPRÉSTIMOS E FINANCIAMENTOS'), '5.02')
        self.assertEqual(_prefixo_grupo(''), 'SEM GRUPO')

    def test_comparacao_ca_sf_mesmo_grupo(self):
        ca = Decimal('498629.63')
        sf = Decimal('496568.43')
        self.assertEqual(ca - sf, Decimal('2061.20'))