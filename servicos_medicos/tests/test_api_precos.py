from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from empresa.models import Empresa
from servicos_medicos.models import Cabecalho, ChaveApiPrecos, Convenio, ServicosMedicos, TabelaPreco


class ApiPrecosTests(TestCase):
    def setUp(self):
        self.emp = Empresa.objects.create(razao='Clínica', cnpj='00000000000100')
        outra = Empresa.objects.create(razao='Outra', cnpj='00000000000200')
        self.conv = Convenio.objects.create(empresa=self.emp, nome='PP SAUDE')
        cab = Cabecalho.objects.create(empresa=self.emp, convenio=self.conv, nome_tabela='TABELA - PP SAUDE')
        s1 = ServicosMedicos.objects.create(codigo='80000046', servicos='US – Doppler hepático')
        s2 = ServicosMedicos.objects.create(codigo='80000048', servicos='Biópsia de mama')
        TabelaPreco.objects.create(empresa=self.emp, convenio=self.conv, cabecalho=cab, codigo_servico=s1,
                                   preco_apartamento=Decimal('280.00'), preco_enfermaria=Decimal('0'))
        TabelaPreco.objects.create(empresa=self.emp, convenio=self.conv, cabecalho=cab, codigo_servico=s2,
                                   preco_apartamento=Decimal('1500.00'), preco_enfermaria=Decimal('0'))
        conv2 = Convenio.objects.create(empresa=outra, nome='OUTRO')
        TabelaPreco.objects.create(empresa=outra, convenio=conv2, codigo_servico=s2,
                                   preco_apartamento=Decimal('999'), preco_enfermaria=Decimal('0'))
        self.reg, self.chave = ChaveApiPrecos.criar(self.emp, 'Agente')
        self.h = {'HTTP_AUTHORIZATION': f'Bearer {self.chave}'}

    def test_sem_chave_ou_chave_errada(self):
        self.assertEqual(self.client.get(reverse('api_precos:precos')).status_code, 401)
        r = self.client.get(reverse('api_precos:precos'), HTTP_AUTHORIZATION='Bearer xyz')
        self.assertEqual(r.status_code, 401)
        self.reg.ativa = False
        self.reg.save()
        self.assertEqual(self.client.get(reverse('api_precos:precos'), **self.h).status_code, 401)

    def test_busca_sem_acento_e_so_da_empresa(self):
        r = self.client.get(reverse('api_precos:precos'), {'q': 'biopsia mama'}, **self.h)
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d['total'], 1)
        self.assertEqual(d['itens'][0]['preco_sem_contraste'], 1500.0)
        self.assertEqual((d['itens'][0]['preco'], d['itens'][0]['preco_formatado']), (1500.0, '1.500,00'))
        self.assertEqual(self.client.get(reverse('api_precos:precos'), {'busca': 'doppler'}, **self.h).json()['total'], 1)
        self.assertEqual(d['itens'][0]['convenio'], 'PP SAUDE')
        self.assertEqual(self.client.get(reverse('api_precos:precos'), {'codigo': '80000046'}, **self.h).json()['total'], 1)
        self.assertEqual(self.client.get(reverse('api_precos:precos'), {'convenio': 'OUTRO'}, **self.h).json()['total'], 0)

    def test_x_api_key_e_convenios_e_metodo(self):
        r = self.client.get(reverse('api_precos:convenios'), HTTP_X_API_KEY=self.chave)
        self.assertEqual(r.json()['convenios'][0]['tabelas'][0]['nome'], 'TABELA - PP SAUDE')
        self.assertEqual(self.client.post(reverse('api_precos:precos'), **self.h).status_code, 405)
        self.reg.refresh_from_db()
        self.assertIsNotNone(self.reg.ultimo_uso)

    def test_chave_guardada_so_como_hash(self):
        self.assertNotEqual(self.reg.hash, self.chave)
        self.assertTrue(self.chave.startswith(self.reg.prefixo))

    def test_tela_de_chaves(self):
        u = User.objects.create_superuser('adm', password='x')
        self.client.force_login(u)
        s = self.client.session
        s['empresa_id'] = self.emp.pk
        s.save()
        r = self.client.post(reverse('servicos_medicos:api_chaves'), {'acao': 'criar', 'nome': 'Teste'})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'sfp_')
        comum = User.objects.create_user('func', password='x')
        self.client.force_login(comum)
        self.assertEqual(self.client.get(reverse('servicos_medicos:api_chaves')).status_code, 302)


class ApiPrecosEnderecosTests(ApiPrecosTests):
    def test_enderecos_alternativos(self):
        for url in ('/api/precos/v1/', '/api/precos/v1/precos', '/api/precos/v1/precos/buscar', '/api/precos/v1/tabela'):
            r = self.client.get(url, {'q': 'mama'}, **self.h)
            self.assertEqual((url, r.status_code, r.json()['total']), (url, 200, 1))
        self.assertEqual(self.client.get('/api/precos/v1/convenios', **self.h).status_code, 200)
