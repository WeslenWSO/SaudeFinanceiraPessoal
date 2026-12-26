from types import SimpleNamespace

from django.test import SimpleTestCase

from contasareceber.views import SEM_COBRANCA, _filtrar_por_cobranca_exibida


def _conta(cobranca):
    return SimpleNamespace(get_cobranca_exibicao=lambda: cobranca)


class FiltroCobrancaTests(SimpleTestCase):
    def setUp(self):
        self.contas = [_conta(c) for c in ('PIX', 'Pix', 'DINHEIRO', '', 'BOLETO')]

    def _nomes(self, marcadas):
        return [c.get_cobranca_exibicao() for c in _filtrar_por_cobranca_exibida(self.contas, marcadas)[0]]

    def test_nenhuma_marcada_traz_todas(self):
        self.assertEqual(len(self._nomes([])), 5)

    def test_varias_marcadas(self):
        self.assertEqual(self._nomes(['PIX', 'DINHEIRO']), ['PIX', 'Pix', 'DINHEIRO'])

    def test_sem_cobranca(self):
        self.assertEqual(self._nomes([SEM_COBRANCA]), [''])

    def test_opcoes_mostram_todas_com_quantidade(self):
        _, opcoes = _filtrar_por_cobranca_exibida(self.contas, ['PIX', 'CHEQUE'])
        self.assertEqual(
            [(o['valor'], o['qtd'], o['marcada']) for o in opcoes],
            [('BOLETO', 1, False), ('CHEQUE', 0, True), ('DINHEIRO', 1, False), ('PIX', 2, True), (SEM_COBRANCA, 1, False)],
        )
