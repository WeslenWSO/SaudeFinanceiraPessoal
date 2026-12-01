from decimal import Decimal

from django.test import SimpleTestCase

from dashboard.conta_azul.sync import _valor_pago_cap_item


class ValorPagoCapTest(SimpleTestCase):
    def test_usa_valor_documento_quando_quitado_sem_liquido_na_api(self):
        item = {'status': 'PAGO', 'valor': '1500.50'}
        vp = _valor_pago_cap_item(
            item,
            status_local='pago',
            valor_doc=Decimal('1500.50'),
        )
        self.assertEqual(vp, Decimal('1500.50'))

    def test_nao_preenche_quando_nao_pago(self):
        item = {'status': 'EM_ABERTO', 'valor': '100'}
        vp = _valor_pago_cap_item(item, status_local='pendente', valor_doc=Decimal('100'))
        self.assertEqual(vp, Decimal('0'))