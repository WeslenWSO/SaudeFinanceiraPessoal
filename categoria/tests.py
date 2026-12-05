from django.test import SimpleTestCase

from categoria.models import Categoria


class CategoriaTipoEmprestimoTest(SimpleTestCase):
    def test_tipo_emprestimos_disponivel(self):
        codigos = [c[0] for c in Categoria.TIPO_CHOICES]
        self.assertIn('E', codigos)

    def test_tipo_estorno_receita_disponivel(self):
        codigos = [c[0] for c in Categoria.TIPO_CHOICES]
        self.assertIn('T', codigos)
