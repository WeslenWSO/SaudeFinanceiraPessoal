import re
import uuid

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import URLPattern, get_resolver

ABERTAS = re.compile(r'^/($|login/|logout/|accounts/login/|admin/(?!backup-banco)|api/precos/|favicon\.ico|static/)')
VALORES = {'int': '1', 'str': 'x', 'slug': 'x', 'path': 'x', 'uuid': str(uuid.UUID(int=1))}


def _rotas(padroes, prefixo='/'):
    for p in padroes:
        texto = str(p.pattern)
        if isinstance(p, URLPattern):
            if '(?P' in texto:
                continue
            texto = texto.replace('/?$', '/').strip('^$').replace('\\', '')
            texto = re.sub(r'<(?:(\w+):)?\w+>', lambda m: VALORES.get(m[1] or 'int', '1'), texto)
            yield prefixo + texto
        else:
            yield from _rotas(p.url_patterns, prefixo + texto.strip('^'))


class SistemaExigeLoginTests(TestCase):
    def test_nenhuma_tela_abre_ou_grava_sem_login(self):
        rotas = [r for r in _rotas(get_resolver().url_patterns) if not ABERTAS.match(r)]
        self.assertGreater(len(rotas), 300)
        for url in rotas:
            for metodo in ('get', 'post'):
                with self.subTest(url=url, metodo=metodo):
                    r = getattr(self.client, metodo)(url)
                    self.assertEqual(r.status_code, 302)
                    self.assertTrue(r.url.startswith('/login/?next='), r.url)

    def test_entrada_continua_aberta(self):
        for url in ('/', '/login/'):
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_api_de_precos_continua_por_chave(self):
        self.assertEqual(self.client.get('/api/precos/v1/precos/').status_code, 401)

    def test_volta_para_a_tela_pedida(self):
        r = self.client.get('/cliente/cliente/?q=ana')
        self.assertEqual(r.url, '/login/?next=/cliente/cliente/%3Fq%3Dana')

    def test_com_login_abre(self):
        self.client.force_login(User.objects.create_user('teste_login'))
        self.assertEqual(self.client.get('/cobranca/cobList/').status_code, 200)
