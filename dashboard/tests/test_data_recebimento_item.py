from datetime import date

from django.test import SimpleTestCase

from dashboard.conta_azul.sync import _data_pagamento_item, _data_recebimento_item


class DataRecebimentoItemTest(SimpleTestCase):
    def test_nao_usa_vencimento_como_recebimento(self):
        item = {
            'status': 'RECEBIDO',
            'pago': '150',
            'data_vencimento': '2026-03-26',
            'data_competencia': '2026-03-26',
        }
        self.assertIsNone(_data_recebimento_item(item))

    def test_usa_data_baixa(self):
        item = {
            'baixas': [{'data_pagamento': '2026-01-27', 'valor_composicao': {'valor_liquido': 150}}],
            'pago': '150',
        }
        self.assertEqual(_data_recebimento_item(item), date(2026, 1, 27))

    def test_cap_ainda_pode_usar_fallback(self):
        item = {
            'status': 'PAGO',
            'pago': '100',
            'data_vencimento': '2026-02-10',
        }
        self.assertEqual(
            _data_pagamento_item(item, date(2026, 1, 1)),
            date(2026, 2, 10),
        )