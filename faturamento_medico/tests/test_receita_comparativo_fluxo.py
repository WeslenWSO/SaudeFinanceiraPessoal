from django.test import SimpleTestCase

from faturamento_medico.services.receita_comparativo_fluxo import (
    status_agendamento_elegivel_faturamento,
)


class StatusAgendamentoElegivelTest(SimpleTestCase):
    def test_concluido_e_variacoes(self):
        self.assertTrue(status_agendamento_elegivel_faturamento('Concluído'))
        self.assertTrue(status_agendamento_elegivel_faturamento('CONCLUIDO'))
        self.assertTrue(status_agendamento_elegivel_faturamento('Realizado'))

    def test_aguardando_faturamento(self):
        self.assertTrue(status_agendamento_elegivel_faturamento('Aguardando faturamento'))
        self.assertTrue(status_agendamento_elegivel_faturamento('Aguardando o faturamento'))

    def test_exclui_outros(self):
        self.assertFalse(status_agendamento_elegivel_faturamento('Confirmado'))
        self.assertFalse(status_agendamento_elegivel_faturamento(''))
        self.assertFalse(status_agendamento_elegivel_faturamento(None))