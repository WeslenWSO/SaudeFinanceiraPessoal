from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase

from fluxo_de_caixa.services.receita_regime_caixa import (
    _soma_baixas_sem_duplicatas_identicas,
    filtrar_baixas_receita_fluxo,
)


class ReceitaRegimeCaixaTest(SimpleTestCase):
    def test_filtra_baixa_duplicada_mesmo_car(self):
        car_id = 99
        baixas = [
            SimpleNamespace(
                pk=1,
                conta_a_receber_id=car_id,
                data_recebimento=date(2026, 1, 6),
                valor_recebido=Decimal('11490.00'),
            ),
            SimpleNamespace(
                pk=2,
                conta_a_receber_id=car_id,
                data_recebimento=date(2026, 1, 6),
                valor_recebido=Decimal('11490.00'),
            ),
        ]
        unicas = filtrar_baixas_receita_fluxo(baixas)
        self.assertEqual(len(unicas), 1)
        self.assertEqual(unicas[0].pk, 1)

    def test_soma_nao_dobra_valor_convenio(self):
        baixas = [
            SimpleNamespace(
                pk=1,
                data_recebimento=date(2026, 1, 6),
                valor_recebido=Decimal('11490'),
            ),
            SimpleNamespace(
                pk=2,
                data_recebimento=date(2026, 1, 6),
                valor_recebido=Decimal('11490'),
            ),
        ]
        self.assertEqual(
            _soma_baixas_sem_duplicatas_identicas(baixas),
            Decimal('11490'),
        )