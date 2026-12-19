from datetime import time

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from empresa.models import Empresa
from usuario.menu import MARCADOR_MENU_CONFIGURADO
from usuario.models import PermissaoMenuUsuario

from .models import FechamentoPonto, Funcionario, JornadaDia, RegistroPonto


def _liberar(user, *codigos):
    PermissaoMenuUsuario.objects.create(usuario=user, codigo=MARCADOR_MENU_CONFIGURADO)
    for c in codigos:
        PermissaoMenuUsuario.objects.create(usuario=user, codigo=c)


class EscalaTests(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(razao='Clínica', cnpj='00000000000100')
        self.gestor = User.objects.create_user('gestor', password='x')
        _liberar(self.gestor, 'escala')
        self.func_user = User.objects.create_user('laura', password='x')
        _liberar(self.func_user, 'minha_escala')

        self.laura = Funcionario.objects.create(empresa=self.empresa, nome='LAURA', setor='RECEPCAO', usuario=self.func_user)
        self.beatriz = Funcionario.objects.create(empresa=self.empresa, nome='BEATRIZ', setor='RECEPCAO')
        for dia in range(4):  # seg-qui 07-12 / 14-18 = 9h
            JornadaDia.objects.create(funcionario=self.laura, dia_semana=dia, entrada=time(7), saida_intervalo=time(12),
                                      retorno_intervalo=time(14), saida=time(18))
        JornadaDia.objects.create(funcionario=self.laura, dia_semana=5, entrada=time(7), saida_intervalo=time(11),
                                  retorno_intervalo=time(13), saida=time(15))

    def _login(self, user):
        self.client.force_login(user)
        s = self.client.session
        s['empresa_id'] = self.empresa.pk
        s.save()

    def test_total_semana_igual_planilha(self):
        self.assertEqual(self.laura.minutos_semana(), 42 * 60)

    def test_gestor_ve_quadro(self):
        self._login(self.gestor)
        r = self.client.get(reverse('escala:semanal'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'LAURA')
        self.assertContains(r, '42:00')

    def test_funcionario_sem_permissao_gestor_redireciona(self):
        self._login(self.func_user)
        r = self.client.get(reverse('escala:semanal'))
        self.assertRedirects(r, reverse('escala:minha_escala'), fetch_redirect_response=False)

    def test_minha_escala_mostra_so_a_propria(self):
        self._login(self.func_user)
        r = self.client.get(reverse('escala:minha_escala'))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'LAURA')
        self.assertNotContains(r, 'BEATRIZ')

    def test_salvar_jornada(self):
        self._login(self.gestor)
        dados = {'nome': 'beatriz', 'setor': 'recepcao', 'ativo': 'on'}
        for d in range(5):
            dados.update({f'd{d}-entrada': '07:00', f'd{d}-saida_intervalo': '11:00',
                          f'd{d}-retorno_intervalo': '13:00', f'd{d}-saida': '17:00'})
        dados.update({'d4-saida_intervalo': '12:00', 'd4-saida': '18:00'})
        r = self.client.post(reverse('escala:funcionario_update', args=[self.beatriz.pk]), dados)
        self.assertRedirects(r, reverse('escala:semanal'), fetch_redirect_response=False)
        self.beatriz.refresh_from_db()
        self.assertEqual(self.beatriz.setor, 'RECEPCAO')
        self.assertEqual(self.beatriz.minutos_semana(), 42 * 60)

    def test_local_do_dia(self):
        self._login(self.gestor)
        dados = {
            'nome': 'JOAO', 'setor': 'RECEPCAO', 'ativo': 'on',
            'd0-local': 'eletros', 'd0-entrada': '13:00', 'd0-saida': '18:00',
            'd4-local': 'RECEPCAO+ENFERMARIA', 'd4-entrada': '13:00', 'd4-saida_intervalo': '17:00',
            'd4-retorno_intervalo': '18:00', 'd4-saida': '22:00',
        }
        self.client.post(reverse('escala:funcionario_create'), dados)
        joao = Funcionario.objects.get(nome='JOAO')
        self.assertEqual(joao.jornada_por_dia()[0].local, 'ELETROS')
        self.assertEqual(joao.minutos_semana(), 13 * 60)
        r = self.client.get(reverse('escala:semanal'))
        self.assertContains(r, 'RECEPCAO+ENFERMARIA')

    def test_escala_mensal_gestor(self):
        self._login(self.gestor)
        JornadaDia.objects.create(funcionario=self.beatriz, dia_semana=0, local='ELETROS',
                                  entrada=time(13), saida=time(18))
        r = self.client.get(reverse('escala:mensal'), {'ano': 2026, 'mes': 12})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'LAURA')
        self.assertContains(r, 'BEATRIZ')
        self.assertContains(r, 'ELETROS')
        r = self.client.get(reverse('escala:mensal'), {'ano': 2026, 'mes': 12, 'funcionario': self.beatriz.pk})
        nomes = {it['funcionario'].nome for sem in r.context['semanas'] for c in sem for it in c['itens']}
        self.assertEqual(nomes, {'BEATRIZ'})

    def test_escala_mensal_bloqueada_para_funcionario(self):
        self._login(self.func_user)
        r = self.client.get(reverse('escala:mensal'))
        self.assertRedirects(r, reverse('escala:minha_escala'), fetch_redirect_response=False)

    def test_intervalo_incompleto_invalido(self):
        self._login(self.gestor)
        dados = {'nome': 'X', 'd0-entrada': '07:00', 'd0-saida_intervalo': '11:00', 'd0-saida': '17:00'}
        r = self.client.post(reverse('escala:funcionario_create'), dados)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Funcionario.objects.filter(nome='X').exists())


class PontoTests(TestCase):
    """Valores conferidos com o espelho de ponto de exemplo (nov/2026)."""

    def setUp(self):
        from io import BytesIO
        from datetime import datetime
        from openpyxl import Workbook

        self.empresa = Empresa.objects.create(razao='Clínica', cnpj='00000000000100')
        self.gestor = User.objects.create_user('rh', password='x')
        _liberar(self.gestor, 'ponto')
        self.laura = Funcionario.objects.create(empresa=self.empresa, nome='LAURA', setor='RECEPCAO')

        wb = Workbook()
        ws = wb.active
        ws.append(['Controle de Frequência / Espelho de Ponto — Laura da Silva M...'])
        ws.append(['Dia', 'Dia da Semana', 'Jornada', 'Entrada', 'Início Do Intervalo', 'Volta Do Intervalo',
                   'Saída', 'Trabalhada', 'Jornada Prevista', 'Extra +', 'Extra -', 'Extra 100%', 'Observações'])
        t = lambda s: time(*map(int, s.split(':'))) if s and ':' in s else (s or None)  # noqa: E731
        for d, e, si, ri, s, prev, e100, obs in [
            ('11/11/2026', '07:57', '12:12', '13:53', '18:25', '8:00', '0:00', ''),
            ('14/11/2026', '10:56', '', '', '15:00', '4:00', '0:00', ''),
            ('16/11/2026', '07:59', '13:01', 'Faltando', 'Faltando', '8:00', '0:00', 'Marcações faltando'),
            ('17/11/2026', '07:56', '12:01', '13:57', '18:00', '8:00', '8:08', ''),
            ('20/11/2026', '10:57', '15:00', '', '', '4:00', '4:03', 'Escala reduzida / Feriado parcial'),
            ('22/11/2026', '', '', '', '', '0:00', '0:00', 'DSR / Domingo'),
        ]:
            ws.append([datetime.strptime(d, '%d/%m/%Y'), '', 'Celetista', t(e), t(si), t(ri), t(s), '', prev,
                       '', '', e100, obs])
        self.xlsx = BytesIO()
        wb.save(self.xlsx)
        self.xlsx.seek(0)
        self.xlsx.name = 'ponto.xlsx'

    def test_ler_excel(self):
        from .ponto import hm, ler_excel

        dados = ler_excel(self.xlsx)
        self.assertEqual(dados['nome'], 'Laura da Silva M')
        d = {l['data'].day: l for l in dados['linhas']}
        self.assertEqual(len(d), 6)
        self.assertEqual((hm(d[11]['trabalhado']), hm(d[11]['extra'])), ('8:47', '0:47'))
        self.assertEqual((hm(d[14]['trabalhado']), d[14]['extra'], d[14]['falta']), ('4:04', 0, 0))
        self.assertEqual((hm(d[16]['trabalhado']), hm(d[16]['falta'])), ('5:02', '2:58'))
        self.assertTrue(d[16]['incompleta'])
        self.assertTrue(d[17]['feriado'])
        self.assertEqual(hm(d[17]['extra100']), '8:08')
        self.assertEqual(hm(d[20]['extra100']), '4:03')

    def test_importar_conferir_salvar_e_banco(self):
        self.client.force_login(self.gestor)
        s = self.client.session
        s['empresa_id'] = self.empresa.pk
        s.save()
        r = self.client.post(reverse('escala:ponto_importar'), {'arquivo': self.xlsx})
        self.assertRedirects(r, reverse('escala:ponto_conferir'), fetch_redirect_response=False)
        imp = self.client.session['ponto_importacao']
        self.assertEqual(imp['funcionario'], self.laura.pk)  # achou pelo primeiro nome

        dados = {'funcionario': self.laura.pk}
        for i, l in enumerate(imp['linhas']):
            dados.update({f'data_{i}': l['data'][8:10] + '/' + l['data'][5:7] + '/' + l['data'][:4],
                          f'prev_{i}': l['previsto'], f'obs_{i}': l['observacao']})
            for c, v in zip(('e', 'si', 'ri', 's'), l['marcacoes']):
                dados[f'{c}_{i}'] = v
            if l['feriado']:
                dados[f'fer_{i}'] = 'on'
        r = self.client.post(reverse('escala:ponto_conferir'), dados)
        self.assertRedirects(r, reverse('escala:ponto_espelho', args=[self.laura.pk, 2026, 11]),
                             fetch_redirect_response=False)
        self.assertEqual(RegistroPonto.objects.filter(funcionario=self.laura).count(), 6)

        r = self.client.get(reverse('escala:ponto_espelho', args=[self.laura.pk, 2026, 11]))
        self.assertEqual(r.context['saldo_fmt'], '+22:11')  # +0:47 − 2:58
        self.assertEqual(r.context['tot']['extra100'], '12:11')
        r = self.client.get(reverse('escala:ponto_resumo'), {'ano': 2026, 'mes': 11})
        self.assertContains(r, '+22:11')

    def test_ponto_exige_permissao(self):
        outro = User.objects.create_user('func', password='x')
        _liberar(outro, 'minha_escala')
        self.client.force_login(outro)
        r = self.client.get(reverse('escala:ponto_resumo'))
        self.assertRedirects(r, reverse('escala:minha_escala'), fetch_redirect_response=False)


class FechamentoTests(TestCase):
    def setUp(self):
        from datetime import date

        self.empresa = Empresa.objects.create(razao='Clínica', cnpj='00000000000100')
        self.gestor = User.objects.create_user('rh', password='x')
        _liberar(self.gestor, 'ponto')
        self.f = Funcionario.objects.create(empresa=self.empresa, nome='LAURA')
        # Novembro: +2:00 e −0:30 = +1:30 ; 1:00 de feriado
        RegistroPonto.objects.create(funcionario=self.f, data=date(2026, 11, 3), extra_min=120)
        RegistroPonto.objects.create(funcionario=self.f, data=date(2026, 11, 4), falta_min=30)
        RegistroPonto.objects.create(funcionario=self.f, data=date(2026, 11, 15), extra100_min=60, feriado=True)
        # Dezembro: folga compensatória de 1:00
        RegistroPonto.objects.create(funcionario=self.f, data=date(2026, 12, 2), falta_min=60)
        self.client.force_login(self.gestor)
        s = self.client.session
        s['empresa_id'] = self.empresa.pk
        s.save()

    def _banco(self, ano, mes):
        from .ponto import banco_ate
        return banco_ate(self.f, ano, mes)

    def _fechar(self, acao, **extra):
        return self.client.post(reverse('escala:ponto_fechar', args=[self.f.pk, 2026, 11]), {'acao': acao, **extra})

    def test_manter_saldo_abate_em_folga(self):
        self._fechar('manter')
        self.assertEqual(self._banco(2026, 11)['saldo'], 90)
        self.assertEqual(self._banco(2026, 12)['saldo'], 30)  # 1:30 − 1:00 de folga

    def test_pagar_zera_para_proximo_mes(self):
        self._fechar('pagar', pagar_extra100='on')
        fc = FechamentoPonto.objects.get(funcionario=self.f)
        self.assertEqual((fc.ajuste_min, fc.ajuste100_min), (90, 0))
        self.assertEqual(self._banco(2026, 11)['saldo'], 0)
        self.assertEqual(self._banco(2026, 12)['saldo'], -60)

    def test_reabrir_devolve_saldo(self):
        self._fechar('pagar')
        self.client.post(reverse('escala:ponto_reabrir', args=[self.f.pk, 2026, 11]))
        self.assertFalse(FechamentoPonto.objects.exists())
        self.assertEqual(self._banco(2026, 11)['saldo'], 90)

    def test_nao_reabre_se_mes_posterior_fechado(self):
        self._fechar('manter')
        self.client.post(reverse('escala:ponto_fechar', args=[self.f.pk, 2026, 12]), {'acao': 'pagar'})
        self.client.post(reverse('escala:ponto_reabrir', args=[self.f.pk, 2026, 11]))
        self.assertEqual(FechamentoPonto.objects.count(), 2)
        self.assertEqual(self._banco(2026, 12)['saldo'], 0)

    def test_importacao_bloqueada_em_mes_fechado(self):
        self._fechar('manter')
        s = self.client.session
        s['ponto_importacao'] = {'nome': '', 'origem': 'excel', 'arquivo': 'x.xlsx', 'funcionario': self.f.pk,
                                 'linhas': [{'data': '2026-11-03', 'marcacoes': ['', '', '', ''],
                                             'previsto': '8:00', 'feriado': False, 'observacao': ''}]}
        s.save()
        r = self.client.post(reverse('escala:ponto_conferir'),
                             {'funcionario': self.f.pk, 'data_0': '03/11/2026', 'prev_0': '8:00'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(RegistroPonto.objects.get(funcionario=self.f, data='2026-11-03').extra_min, 120)


class TextoColadoTests(TestCase):
    TEXTO = (
        "02/11/2026\tSegunda-feira\tCeletista 220 horas fle...\t\t\t\t\n"
        "03/11/2026\tTerça-feira\tCeletista 220 horas fle...\t07:24\t12:00\t13:00\t17:38\n"
        "07/11/2026\tSábado\tCeletista 220 horas fle...\tFaltando\t\t\tFaltando\n"
        "16/11/2026\tSegunda-feira\tCeletista 220 horas fle...\t07:33\t11:56\t13:01\tFaltando\n"
        "18/11/2026\tQuarta-feira\tCeletista 220 horas fle...\t07:23\tFaltando\tFaltando\t17:51\n"
        "20/11/2026\tSexta-feira\tCeletista 220 horas fle...\t07:19\t11:50\t12:55\t15:44\n"
    )

    def test_ler_texto(self):
        from datetime import time

        from .ponto import ler_texto

        linhas = {l['data'].day: l for l in ler_texto(self.TEXTO)['linhas']}
        self.assertEqual(len(linhas), 6)
        self.assertTrue(linhas[2]['feriado'])            # Finados
        self.assertTrue(linhas[20]['feriado'])           # Consciência Negra
        self.assertEqual(linhas[20]['extra100'], 4 * 60 + 31 + 2 * 60 + 49)
        self.assertEqual(linhas[3]['marcacoes'], [time(7, 24), time(12), time(13), time(17, 38)])
        self.assertEqual(linhas[7]['marcacoes'], [None] * 4)
        self.assertEqual(linhas[16]['marcacoes'][3], None)
        self.assertEqual(linhas[18]['marcacoes'], [time(7, 23), None, None, time(17, 51)])
        self.assertIsNone(linhas[3]['previsto'])

    def test_importar_texto_com_jornada_informada(self):
        empresa = Empresa.objects.create(razao='Clínica', cnpj='00000000000100')
        u = User.objects.create_user('rh', password='x')
        _liberar(u, 'ponto')
        f = Funcionario.objects.create(empresa=empresa, nome='ISABEL')
        self.client.force_login(u)
        s = self.client.session
        s['empresa_id'] = empresa.pk
        s.save()
        r = self.client.post(reverse('escala:ponto_importar'), {
            'texto': self.TEXTO, 'funcionario': f.pk, 'previsto_origem': 'informar',
            'prev_semana': '8:48', 'prev_sabado': '0:00'})
        self.assertRedirects(r, reverse('escala:ponto_conferir'))
        prev = {l['data']: l['previsto'] for l in self.client.session['ponto_importacao']['linhas']}
        self.assertEqual(prev['2026-11-03'], '8:48')
        self.assertEqual(prev['2026-11-07'], '0:00')
        self.assertEqual(prev['2026-11-02'], '0:00')


class ModeloPlanilhaTests(TestCase):
    def test_modelo_volta_na_importacao(self):
        """Gera o modelo, preenche dois dias e lê de volta com o mesmo importador."""
        import io
        from datetime import date, time

        from openpyxl import load_workbook

        from .ponto import gerar_modelo, ler_excel

        wb = load_workbook(io.BytesIO(gerar_modelo('ISABEL', 2026, 11, {i: 528 for i in range(5)})))
        ws = wb.active
        linhas = {ws.cell(r, 1).value.date() if hasattr(ws.cell(r, 1).value, 'date') else ws.cell(r, 1).value: r
                  for r in range(5, ws.max_row + 1)}
        r3 = linhas[date(2026, 11, 3)]
        for col, h in zip(range(3, 7), (time(7, 24), time(12), time(13), time(17, 38))):
            ws.cell(r3, col).value = h
        r20 = linhas[date(2026, 11, 20)]
        ws.cell(r20, 3).value, ws.cell(r20, 6).value = time(7, 19), time(11, 19)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        dados = ler_excel(buf)
        self.assertEqual(dados['nome'], 'ISABEL')
        self.assertEqual(len(dados['linhas']), 30)
        por_dia = {l['data'].day: l for l in dados['linhas']}
        self.assertEqual((por_dia[3]['previsto'], por_dia[3]['trabalhado'], por_dia[3]['extra']), (528, 554, 26))
        self.assertTrue(por_dia[20]['feriado'])
        self.assertEqual(por_dia[20]['extra100'], 240)
        self.assertEqual(por_dia[7]['previsto'], 0)
        self.assertEqual(por_dia[4]['falta'], 528)  # dia útil em branco = falta


class SaldoInicialTests(TestCase):
    def setUp(self):
        from datetime import date

        self.empresa = Empresa.objects.create(razao='Clínica', cnpj='00000000000100')
        u = User.objects.create_user('rh', password='x')
        _liberar(u, 'ponto')
        self.f = Funcionario.objects.create(empresa=self.empresa, nome='ISABEL')
        RegistroPonto.objects.create(funcionario=self.f, data=date(2026, 10, 5), extra_min=600)  # antes: ignorado
        RegistroPonto.objects.create(funcionario=self.f, data=date(2026, 11, 3), extra_min=26)
        self.client.force_login(u)
        s = self.client.session
        s['empresa_id'] = self.empresa.pk
        s.save()

    def _banco(self, ano, mes):
        from .ponto import banco_ate
        self.f.refresh_from_db()
        return banco_ate(self.f, ano, mes)

    def test_lancar_saldo_inicial(self):
        self.client.post(reverse('escala:ponto_saldo_inicial'), {
            f'ref_{self.f.pk}': '2026-11', f'saldo_{self.f.pk}': '-4:15'})
        self.assertEqual(self._banco(2026, 11)['saldo'], -255 + 26)
        self.assertEqual(self._banco(2026, 10), {'saldo': 0, 'extra100': 0})

    def test_fechamento_considera_saldo_inicial(self):
        self.client.post(reverse('escala:ponto_saldo_inicial'), {
            f'ref_{self.f.pk}': '2026-11', f'saldo_{self.f.pk}': '+12:30'})
        self.client.post(reverse('escala:ponto_fechar', args=[self.f.pk, 2026, 11]), {'acao': 'pagar'})
        fc = FechamentoPonto.objects.get()
        self.assertEqual((fc.saldo_anterior_min, fc.saldo_mes_min, fc.ajuste_min), (750, 26, 776))
        self.assertEqual(self._banco(2026, 11)['saldo'], 0)
        r = self.client.get(reverse('escala:ponto_saldo_inicial'))
        self.assertContains(r, 'Já tem mês fechado')


class DomingoFolgaTests(TestCase):
    def test_domingo_previsto_zero_ao_salvar(self):
        empresa = Empresa.objects.create(razao='Clínica', cnpj='00000000000100')
        u = User.objects.create_user('rh', password='x')
        _liberar(u, 'ponto')
        f = Funcionario.objects.create(empresa=empresa, nome='ISABEL')
        self.client.force_login(u)
        s = self.client.session
        s['empresa_id'] = empresa.pk
        s['ponto_importacao'] = {'nome': '', 'origem': 'excel', 'arquivo': 'x.xlsx', 'funcionario': f.pk,
                                 'linhas': [{'data': '2026-10-11', 'marcacoes': ['', '', '', ''],
                                             'previsto': '8:00', 'feriado': False, 'observacao': ''}]}
        s.save()
        self.client.post(reverse('escala:ponto_conferir'),
                         {'funcionario': f.pk, 'data_0': '11/10/2026', 'prev_0': '8:00'})
        reg = RegistroPonto.objects.get(funcionario=f)
        self.assertEqual((reg.previsto_min, reg.falta_min), (0, 0))


class CorrigirDiaTests(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(razao='Clínica', cnpj='00000000000100')
        u = User.objects.create_user('rh', password='x')
        _liberar(u, 'ponto')
        self.f = Funcionario.objects.create(empresa=self.empresa, nome='ISABEL')
        self.client.force_login(u)
        s = self.client.session
        s['empresa_id'] = self.empresa.pk
        s.save()

    def test_meia_noite_e_sem_marcacao(self):
        from datetime import time

        from .ponto import para_hora
        self.assertIsNone(para_hora('00:00'))
        self.assertIsNone(para_hora(time(0, 0)))
        self.assertEqual(para_hora('07:30'), time(7, 30))

    def test_corrigir_dia(self):
        url = reverse('escala:ponto_dia', args=[self.f.pk, '2026-10-02'])
        self.assertEqual(self.client.get(url).status_code, 200)
        r = self.client.post(url, {'e': '12:40', 'si': '17:00', 'ri': '18:00', 's': '21:58', 'prev': '8:00', 'obs': 'ajuste'})
        self.assertRedirects(r, reverse('escala:ponto_espelho', args=[self.f.pk, 2026, 10]))
        reg = RegistroPonto.objects.get(funcionario=self.f, data='2026-10-02')
        self.assertEqual((reg.trabalhado_min, reg.extra_min, reg.falta_min, reg.origem), (498, 18, 0, 'manual'))

    def test_mes_fechado_nao_corrige(self):
        FechamentoPonto.objects.create(funcionario=self.f, ano=2026, mes=10, acao='manter')
        self.client.post(reverse('escala:ponto_dia', args=[self.f.pk, '2026-10-02']), {'e': '08:00', 's': '17:00'})
        self.assertFalse(RegistroPonto.objects.exists())


class EspelhoSaldoTests(TestCase):
    def test_colunas_saldo_mes_e_acumulado(self):
        from datetime import date

        empresa = Empresa.objects.create(razao='Clínica', cnpj='00000000000100')
        u = User.objects.create_user('rh', password='x')
        _liberar(u, 'ponto')
        f = Funcionario.objects.create(empresa=empresa, nome='ISABEL', banco_inicial_ref=date(2026, 10, 1),
                                       banco_inicial_min=12 * 60)
        RegistroPonto.objects.create(funcionario=f, data=date(2026, 10, 1), extra_min=20)
        RegistroPonto.objects.create(funcionario=f, data=date(2026, 10, 2), falta_min=480)
        self.client.force_login(u)
        s = self.client.session
        s['empresa_id'] = empresa.pk
        s.save()
        r = self.client.get(reverse('escala:ponto_espelho', args=[f.pk, 2026, 10]))
        self.assertEqual(r.context['saldo_anterior'], 720)
        self.assertEqual([(l['mes_acum'], l['acum']) for l in r.context['linhas']], [(20, 740), (-460, 260)])


class FeriadoEmDobroTests(TestCase):
    def test_exemplo_anterior_2h_mais_feriado_8h(self):
        from datetime import date, time

        from .ponto import banco_ate, calcular_dia

        c = calcular_dia([time(8), time(12), time(13), time(17)], 480, feriado=True)
        self.assertEqual((c['trabalhado'], c['extra'], c['falta'], c['extra100']), (480, 960, 0, 480))
        empresa = Empresa.objects.create(razao='Clínica', cnpj='00000000000100')
        f = Funcionario.objects.create(empresa=empresa, nome='ISABEL', banco_inicial_ref=date(2026, 10, 1),
                                       banco_inicial_min=120)
        reg = RegistroPonto(funcionario=f, data=date(2026, 10, 12), entrada=time(8), saida_intervalo=time(12),
                            retorno_intervalo=time(13), saida=time(17), previsto_min=480, feriado=True)
        reg.recalcular()
        reg.save()
        self.assertEqual(banco_ate(f, 2026, 10)['saldo'], 18 * 60)
