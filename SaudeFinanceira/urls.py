"""
URL configuration for SaudeFinanceira project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.views.generic.base import RedirectView

from accounts.views import (
    backup_agendamento_config_view,
    backup_banco_download,
    backup_banco_view,
)


def _redirect_accounts_login(request):
    """Compatível com @login_required e links antigos que usam /accounts/login/."""
    from django.shortcuts import redirect
    q = request.GET.urlencode()
    return redirect(f'/login/?{q}' if q else '/login/')


urlpatterns = [
    # Antes do Django admin (senão /admin/backup-banco/ vira 404)
    path('admin/backup-banco/', backup_banco_view, name='backup_banco'),
    path(
        'admin/backup-banco/download/<str:nome>/',
        backup_banco_download,
        name='backup_banco_download',
    ),
    path(
        'admin/backup-banco/config/',
        backup_agendamento_config_view,
        name='backup_agendamento_config',
    ),
    path('admin/', admin.site.urls),
    path('favicon.ico', RedirectView.as_view(url='/static/icons/favicon.ico', permanent=True)),
    path('accounts/login/', _redirect_accounts_login, name='accounts_login_redirect'),
    path('', include('accounts.urls')),
    path('dash/', include('dashboard.urls')),
    # path('banco/', include('contabanco.urls')),
    path('socio/', include('socio.urls')),
    path('contasapagar/', include('contasapagar.urls')),
    path('cobranca/', include('cobranca.urls')),
    path('cliente/', include('cliente.urls')),
    path('fornecedor/', include('fornecedor.urls')),
    path('estoque/', include('estoque.urls', namespace='estoque')),
    path('inventario/', include('inventario.urls', namespace='inventario')),
    path('categoria/', include('categoria.urls')),
    path('regrarateio/', include('regrarateio.urls')),
    path('regraImposto/', include('regraImposto.urls')),
    path('usuario/', include('usuario.urls')),
    path('empresa/', include('empresa.urls')),
    path('notasfiscais/', include('notasfiscais.urls')),
    path('nfse/', include('notasfiscais.urls', namespace='nfse')),
    path('relatoriorecebiveis/', include('relatoriorecebiveis.urls', namespace='relatoriorecebiveis')),
    path("extrato/", include(("extrato.urls", "extrato"), namespace="extrato")),
    path('contasareceber/', include('contasareceber.urls', namespace='contasareceber')),
    path('faturamento_medico/', include('faturamento_medico.urls', namespace='faturamento_medico')),
    path('servicos_medicos/', include('servicos_medicos.urls', namespace='servicos_medicos')),
    path('api/precos/v1/', include('servicos_medicos.urls_api', namespace='api_precos')),
    path('fluxo_de_caixa/', include('fluxo_de_caixa.urls', namespace='fluxo_de_caixa')),
    path('notafiscalentrada/', include('notafiscalentrada.urls', namespace='notafiscalentrada')),
    path('regraconciliacao/', include('regraConciliacao.urls', namespace='regraConciliacao')),
    path('emprestimos/', include('emprestimos.urls', namespace='emprestimos')),
    path('planejamento/', include('planejamento_orcamentario.urls', namespace='planejamento_orcamentario')),
    path('agendador/', include('agendador_tarefas.urls', namespace='agendador_tarefas')),
    path('escala/', include('escala.urls', namespace='escala')),
    path('opcartao/', include('OPCARTAO.urls', namespace='opcartao')),
    path('indicadores/', include('indicadores.urls', namespace='indicadores')),
    path('orcamento-compra/', include('orcamento_compra.urls', namespace='orcamento_compra')),

]

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATICFILES_DIRS[0])
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
