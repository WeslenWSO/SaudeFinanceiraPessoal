from datetime import time

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from empresa.models import Empresa
from usuario.menu import MARCADOR_MENU_CONFIGURADO
from usuario.models import PermissaoMenuUsuario

from .models import Funcionario, JornadaDia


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

    def test_intervalo_incompleto_invalido(self):
        self._login(self.gestor)
        dados = {'nome': 'X', 'd0-entrada': '07:00', 'd0-saida_intervalo': '11:00', 'd0-saida': '17:00'}
        r = self.client.post(reverse('escala:funcionario_create'), dados)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Funcionario.objects.filter(nome='X').exists())
