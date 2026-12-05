from django.test import SimpleTestCase

from dashboard.conta_azul.venda_nfse import (
    _garantir_pagamento_na_discriminacao,
    mesclar_discriminacao_conta_azul,
    montar_discriminacao_venda_ca,
)
from notasfiscais.discriminacao_nfse import discriminacao_ca_deve_atualizar


class VendaNfseEnriquecimentoTest(SimpleTestCase):
    def test_discriminacao_com_pagamento_na_venda(self):
        envelope = {
            'venda': {
                'observacao': (
                    'EXAME RX\nPACIENTE: MARIA\nPAGAMENTO: DINHEIRO R$ 150,00'
                ),
            },
        }
        disc = montar_discriminacao_venda_ca(envelope)
        self.assertIn('PAGAMENTO', disc.upper())
        self.assertIn('MARIA', disc)

    def test_garantir_clausula_pagamento(self):
        out = _garantir_pagamento_na_discriminacao('EXAME US', 'Cartão de Crédito')
        self.assertIn('PAGAMENTO:', out)
        self.assertIn('Cartão', out)

    def test_mescla_itens_da_venda_com_paciente(self):
        envelope = {
            'venda': {
                'observacao': (
                    'PACIENTE: ANTONIA / CPF: 307.857.582-91 / PARCERIA: MEDICOS PARCEIROS / '
                    'PAGAMENTO: DINHEIRO'
                ),
            },
        }
        itens = [
            {
                'descricao': 'US - ABDOME TOTAL',
                'quantidade': 1,
                'valor': 160,
            },
        ]
        disc = montar_discriminacao_venda_ca(envelope, itens)
        self.assertIn('US - ABDOME TOTAL', disc)
        self.assertIn('160,00', disc)
        self.assertIn('PACIENTE:', disc.upper())
        linhas = [l for l in disc.splitlines() if l.strip()]
        self.assertGreaterEqual(len(linhas), 2)
        self.assertIn('ABDOME', linhas[0])

    def test_discriminacao_ca_deve_atualizar_sem_linha_servico(self):
        antiga = (
            'PACIENTE: ANTONIA MARIA DE ARAUJO SILVA / CPF: 307.857.582-91 / '
            'PARCERIA: MEDICOS PARCEIROS / PAGAMENTO: DINHEIRO'
        )
        nova = mesclar_discriminacao_conta_azul(
            '1 US - ABDOME TOTAL. 160,00',
            antiga,
        )
        self.assertTrue(discriminacao_ca_deve_atualizar(antiga, nova))
