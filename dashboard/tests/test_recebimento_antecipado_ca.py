from datetime import date

from django.test import SimpleTestCase

from dashboard.conta_azul.sync import (
    _janela_vencimento_recebimento_antecipado,
    _precisa_detalhe_parcela,
    _precisa_detalhe_parcela_recebimento_antecipado,
    _recebimento_antecipado_no_periodo,
)


class RecebimentoAntecipadoCATest(SimpleTestCase):
    def test_detecta_recebimento_antes_do_vencimento(self):
        item = {
            'status': 'RECEBIDO',
            'data_pagamento': '2026-01-05',
            'data_vencimento': '2026-01-21',
            'data_competencia': '2026-01-21',
            'pago': '291.85',
        }
        de, ate = date(2026, 1, 1), date(2026, 1, 31)
        self.assertTrue(_recebimento_antecipado_no_periodo(item, de, ate))
        self.assertTrue(_precisa_detalhe_parcela_recebimento_antecipado(item, de, ate))
        self.assertTrue(_precisa_detalhe_parcela(item, data_de=de, data_ate=ate))

    def test_nao_marca_quando_recebimento_no_vencimento(self):
        item = {
            'status': 'RECEBIDO',
            'data_pagamento': '2026-01-21',
            'data_vencimento': '2026-01-21',
        }
        de, ate = date(2026, 1, 1), date(2026, 1, 31)
        self.assertFalse(_recebimento_antecipado_no_periodo(item, de, ate))

    def test_janela_vencimento_antecipado_cobre_emissao_futura_no_mes(self):
        de, ate = date(2026, 1, 1), date(2026, 1, 31)
        venc_de, venc_ate = _janela_vencimento_recebimento_antecipado(de, ate)
        self.assertLessEqual(venc_de, date(2026, 1, 21))
        self.assertGreaterEqual(venc_ate, date(2026, 1, 21))