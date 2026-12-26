from itertools import product

from django.test import SimpleTestCase

from faturamento_medico.services.atualizar_faturamento_convenio import _similaridade
from faturamento_medico.services.vincular_nota_solicitante import (
    SIMILARIDADE_MIN_PACIENTE,
    _nomes_similares,
)


class NomesSimilaresTests(SimpleTestCase):
    """O atalho de velocidade não pode mudar quais notas casam com o paciente."""

    NOMES = [
        '', ' ', '-', 'ANA', 'Ana Souza', 'ANA SOUSA', 'ANA PAULA SOUZA',
        'José da Silva', 'JOSE DA SILVA', 'JOSE  DA  SILVA', 'JOSEFA DA SILVA',
        'JOSE DA SILVA LIMA', 'JOAO DA SILVA', 'MARIA APARECIDA DOS SANTOS',
        'MARIA APARECIDA SANTOS', 'MARIA AP DOS SANTOS', 'MARINA APARECIDA SANTOS',
        'SANTOS MARIA APARECIDA', 'EMPRESA MODELO LTDA',
    ]

    def test_mesmo_resultado_da_comparacao_completa(self):
        for a, b in product(self.NOMES, repeat=2):
            with self.subTest(a=a, b=b):
                self.assertEqual(
                    _nomes_similares(a, b),
                    _similaridade(a, b) >= SIMILARIDADE_MIN_PACIENTE,
                )
