from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import URLPattern, reverse

from servicos_medicos import urls


class ExigeLoginTests(TestCase):
    """Nenhuma tela de servicos_medicos pode abrir (ou gravar) sem login."""

    def _rotas(self):
        for rota in urls.urlpatterns:
            if isinstance(rota, URLPattern) and rota.name:
                args = [1] if 'pk' in str(rota.pattern) else []
                yield reverse(f'servicos_medicos:{rota.name}', args=args)

    def test_sem_login_vai_para_o_login(self):
        rotas = list(self._rotas())
        self.assertGreaterEqual(len(rotas), 19)
        for url in rotas:
            for metodo in ('get', 'post'):
                with self.subTest(url=url, metodo=metodo):
                    r = getattr(self.client, metodo)(url)
                    self.assertEqual(r.status_code, 302)
                    self.assertIn('login', r.url)

    def test_com_login_abre(self):
        self.client.force_login(User.objects.create_user('teste_login'))
        r = self.client.get(reverse('servicos_medicos:tabela_list'))
        self.assertEqual(r.status_code, 200)
