from django.test import TestCase

from empresa.models import Empresa
from fluxo_de_caixa.services.lancamentos_celula import (
    aplicar_categoria_lancamentos_celula,
    tipo_categoria_para_bloco,
)


class LancamentosCelulaCategoriaTest(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(razao='Teste LTDA', cnpj='00000000000101')

    def test_tipo_categoria_para_bloco(self):
        self.assertEqual(tipo_categoria_para_bloco('receita'), 'R')
        self.assertEqual(tipo_categoria_para_bloco('estorno'), 'T')
        self.assertEqual(tipo_categoria_para_bloco('despesa'), 'D')

    def test_aplicar_sem_selecao(self):
        n, err = aplicar_categoria_lancamentos_celula(self.empresa, 'despesa', [], 1)
        self.assertEqual(n, 0)
        self.assertEqual(err, 'Nenhum lançamento selecionado.')