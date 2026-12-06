from datetime import date
from decimal import Decimal

from django.test import TestCase

from categoria.models import Categoria
from contasareceber.models import BaixaContaAReceber, ContaAReceber
from dashboard.conta_azul.conferencia_receitas import (
    alinhar_baixas_fluxo_car_ca,
    listar_ca_sem_contribuicao_fluxo_mes,
    listar_cars_baixa_desalinhada_recebimento,
    _titulos_sf_fluxo_recebidos,
)
from empresa.models import Empresa


class ConferenciaReceitasTest(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(razao='Teste Ltda', cnpj='00000000000100')
        self.cat = Categoria.objects.create(
            empresa=self.empresa,
            nome='3.01 RECEITAS CONVENIOS',
            tipo='R',
            grupo='3.01',
        )

    def test_fluxo_usa_baixa_no_mes(self):
        car = ContaAReceber.objects.create(
            empresa=self.empresa,
            categoria=self.cat,
            cliente='Convênio X',
            valor_a_receber=Decimal('100'),
            valor_recebido=Decimal('100'),
            data_recebimento=date(2026, 1, 15),
            status='pago',
            conta_azul_parcela_id='ca-parcela-1',
        )
        BaixaContaAReceber.objects.create(
            conta_a_receber=car,
            empresa=self.empresa,
            data_recebimento=date(2026, 1, 15),
            valor_recebido=Decimal('100'),
        )
        m = _titulos_sf_fluxo_recebidos(
            self.empresa,
            date(2026, 1, 1),
            date(2026, 1, 31),
        )
        self.assertEqual(m['ca-parcela-1']['valor'], Decimal('100'))

    def test_baixa_fora_mes_lista_desalinhamento(self):
        car = ContaAReceber.objects.create(
            empresa=self.empresa,
            categoria=self.cat,
            cliente='Convênio Y',
            valor_a_receber=Decimal('200'),
            valor_recebido=Decimal('200'),
            data_recebimento=date(2026, 1, 20),
            status='pago',
            conta_azul_parcela_id='ca-parcela-2',
        )
        BaixaContaAReceber.objects.create(
            conta_a_receber=car,
            empresa=self.empresa,
            data_recebimento=date(2026, 2, 5),
            valor_recebido=Decimal('200'),
        )
        des = listar_cars_baixa_desalinhada_recebimento(
            self.empresa,
            date(2026, 1, 1),
            date(2026, 1, 31),
        )
        self.assertEqual(len(des), 1)
        sf = _titulos_sf_fluxo_recebidos(
            self.empresa,
            date(2026, 1, 1),
            date(2026, 1, 31),
        )
        self.assertNotIn('ca-parcela-2', sf)

    def test_alinhar_baixa_unica(self):
        car = ContaAReceber.objects.create(
            empresa=self.empresa,
            categoria=self.cat,
            cliente='Convênio Z',
            valor_a_receber=Decimal('300'),
            valor_recebido=Decimal('300'),
            data_recebimento=date(2026, 1, 10),
            status='pago',
            conta_azul_parcela_id='ca-parcela-3',
        )
        bx = BaixaContaAReceber.objects.create(
            conta_a_receber=car,
            empresa=self.empresa,
            data_recebimento=date(2026, 3, 1),
            valor_recebido=Decimal('300'),
        )
        stats = alinhar_baixas_fluxo_car_ca(
            self.empresa,
            date(2026, 1, 1),
            date(2026, 1, 31),
        )
        self.assertEqual(stats['ajustados'], 1)
        bx.refresh_from_db()
        self.assertEqual(bx.data_recebimento, date(2026, 1, 10))
        m = _titulos_sf_fluxo_recebidos(
            self.empresa,
            date(2026, 1, 1),
            date(2026, 1, 31),
        )
        self.assertEqual(m['ca-parcela-3']['valor'], Decimal('300'))

    def test_lista_ca_sem_fluxo_mostra_dia_sf(self):
        car = ContaAReceber.objects.create(
            empresa=self.empresa,
            categoria=self.cat,
            cliente='Convênio W',
            valor_a_receber=Decimal('150'),
            valor_recebido=Decimal('150'),
            data_recebimento=date(2026, 1, 12),
            status='pago',
            conta_azul_parcela_id='ca-parcela-w',
        )
        BaixaContaAReceber.objects.create(
            conta_a_receber=car,
            empresa=self.empresa,
            data_recebimento=date(2026, 2, 1),
            valor_recebido=Decimal('150'),
        )
        ca = {
            'ca-parcela-w': {
                'valor': Decimal('150'),
                'grupo': '3.01 RECEITAS CONVENIOS',
                'categoria_nome': '3.01 RECEITAS CONVENIOS',
                'categoria_tipo': 'R',
                'desc': 'Cliente W',
                'data_recebimento': date(2026, 1, 12),
            },
        }
        sf = _titulos_sf_fluxo_recebidos(
            self.empresa,
            date(2026, 1, 1),
            date(2026, 1, 31),
        )
        linhas = listar_ca_sem_contribuicao_fluxo_mes(
            self.empresa,
            date(2026, 1, 1),
            date(2026, 1, 31),
            ca,
            sf,
        )
        self.assertEqual(len(linhas), 1)
        self.assertEqual(linhas[0]['data_ca'], date(2026, 1, 12))
        self.assertEqual(linhas[0]['data_sf_car'], date(2026, 1, 12))
        self.assertEqual(linhas[0]['datas_baixa_sf'], [date(2026, 2, 1)])
        self.assertIn('outro mês', linhas[0]['situacao_sf'].lower())