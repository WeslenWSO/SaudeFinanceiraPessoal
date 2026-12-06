from datetime import date

from django.test import SimpleTestCase

from dashboard.conta_azul.sync import (
    MAX_DIAS_JANELA_VENCIMENTO_CA_API,
    _janela_vencimento_busca_com_pagamento,
    _janela_vencimento_busca_por_competencia_mes,
    _janelas_vencimento_busca_receitas_pagamento,
    _params_busca_despesas,
    _params_busca_receitas,
)


class ContaAzulParamsBuscaTest(SimpleTestCase):
    def test_janela_vencimento_no_maximo_365_dias(self):
        de, ate = date(2026, 1, 1), date(2026, 1, 31)
        venc_de, venc_ate = _janela_vencimento_busca_com_pagamento(de, ate)
        dias = (venc_ate - venc_de).days + 1
        self.assertLessEqual(dias, MAX_DIAS_JANELA_VENCIMENTO_CA_API)
        self.assertGreaterEqual(venc_ate, ate)

    def test_despesas_por_pagamento_nao_usa_janela_de_6_anos(self):
        de, ate = date(2026, 1, 1), date(2026, 1, 31)
        params = _params_busca_despesas(de, ate, por_pagamento=True)
        venc_de = date.fromisoformat(params['data_vencimento_de'])
        venc_ate = date.fromisoformat(params['data_vencimento_ate'])
        self.assertLessEqual((venc_ate - venc_de).days + 1, 365)
        self.assertNotEqual(venc_de.year, de.year - 5)

    def test_receitas_por_recebimento_respeita_limite_vencimento(self):
        de, ate = date(2026, 1, 1), date(2026, 1, 31)
        params = _params_busca_receitas(de, ate, por_recebimento=True)
        venc_de = date.fromisoformat(params['data_vencimento_de'])
        venc_ate = date.fromisoformat(params['data_vencimento_ate'])
        self.assertLessEqual((venc_ate - venc_de).days + 1, 365)

    def test_janelas_busca_receitas_tiling_sem_lacunas(self):
        de, ate = date(2026, 1, 1), date(2026, 1, 31)
        janelas = _janelas_vencimento_busca_receitas_pagamento(de, ate)
        self.assertGreaterEqual(len(janelas), 2)
        for venc_de, venc_ate in janelas:
            self.assertLessEqual((venc_ate - venc_de).days + 1, 365)
        janelas_ord = sorted(janelas, key=lambda t: t[0])
        union_de, union_ate = janelas_ord[0][0], janelas_ord[-1][1]
        self.assertLessEqual(union_de, de)
        self.assertGreaterEqual(union_ate, ate)

    def test_janela_competencia_cobre_vencimento_apos_recebimento_antecipado(self):
        de, ate = date(2026, 1, 1), date(2026, 1, 31)
        venc_de, venc_ate = _janela_vencimento_busca_por_competencia_mes(de, ate)
        vencimento_emissao = date(2026, 1, 21)
        self.assertLessEqual(venc_de, vencimento_emissao)
        self.assertGreaterEqual(venc_ate, vencimento_emissao)
        self.assertLessEqual((venc_ate - venc_de).days + 1, MAX_DIAS_JANELA_VENCIMENTO_CA_API)