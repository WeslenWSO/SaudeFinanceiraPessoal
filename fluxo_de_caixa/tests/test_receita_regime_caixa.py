from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase

from fluxo_de_caixa.services.receita_regime_caixa import (
    _soma_baixas_sem_duplicatas_identicas,
    contribuicao_receita_car_periodo,
    filtrar_baixas_receita_fluxo,
)


class ReceitaRegimeCaixaTest(SimpleTestCase):
    def test_filtra_baixa_duplicada_mesmo_car(self):
        car_id = 99
        car = SimpleNamespace(pk=car_id, status='pago', conta_azul_parcela_id='')
        baixas = [
            SimpleNamespace(
                pk=1,
                conta_a_receber_id=car_id,
                conta_a_receber=car,
                data_recebimento=date(2026, 1, 6),
                valor_recebido=Decimal('11490.00'),
            ),
            SimpleNamespace(
                pk=2,
                conta_a_receber_id=car_id,
                conta_a_receber=car,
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

    def test_ignora_baixa_de_car_cancelado(self):
        baixas = [
            SimpleNamespace(
                pk=1,
                conta_a_receber_id=1,
                conta_a_receber=SimpleNamespace(
                    pk=1,
                    status='cancelado',
                    conta_azul_parcela_id='abc',
                ),
                data_recebimento=date(2026, 1, 7),
                valor_recebido=Decimal('11376.45'),
            ),
            SimpleNamespace(
                pk=2,
                conta_a_receber_id=2,
                conta_a_receber=SimpleNamespace(
                    pk=2,
                    status='pago',
                    conta_azul_parcela_id='abc',
                ),
                data_recebimento=date(2026, 1, 7),
                valor_recebido=Decimal('11376.45'),
            ),
        ]
        unicas = filtrar_baixas_receita_fluxo(baixas)
        self.assertEqual(len(unicas), 1)
        self.assertEqual(unicas[0].pk, 2)

    def test_contribuicao_zero_se_cancelado(self):
        car = SimpleNamespace(
            status='cancelado',
            data_recebimento=date(2026, 1, 7),
            valor_recebido=Decimal('100'),
            valor_a_receber=Decimal('100'),
            baixas=SimpleNamespace(filter=lambda **kw: []),
        )
        car.baixas.filter = lambda **kw: []
        self.assertEqual(
            contribuicao_receita_car_periodo(car, date(2026, 1, 1), date(2026, 1, 31)),
            Decimal('0'),
        )