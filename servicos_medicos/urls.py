from django.conf.urls.static import static
from django.urls import path
from django.contrib.auth.decorators import login_required

from . import api_precos
from .views import *

from SaudeFinanceira import settings

app_name = 'servicos_medicos'

urlpatterns = [
    # Convenio
    path("convenio/", login_required(ConvenioList.as_view()), name='convenio_list'),
    path("convenio/create/", login_required(ConvenioCreate.as_view()), name='convenio_create'),
    path("convenio/<pk>/update/", login_required(ConvenioUpdate.as_view()), name='convenio_update'),

    # ServicosMedicos
    path("servicos/", login_required(ServicosMedicosList.as_view()), name='servicos_list'),
    path("servicos/create/", login_required(ServicosMedicosCreate.as_view()), name='servicos_create'),
    path("servicos/<pk>/update/", login_required(ServicosMedicosUpdate.as_view()), name='servicos_update'),
    path("servicos/modelo-excel/", servicos_modelo_excel, name='servicos_modelo_excel'),
    path("servicos/importar/", servicos_importar_excel, name='servicos_importar_excel'),


    # TabelaPreco
    path("tabela/", login_required(TabelaPrecoList.as_view()), name='tabela_list'),
    path("api/chaves/", login_required(api_precos.chaves), name="api_chaves"),
    path("tabela/grid/atualizar/", login_required(TabelaPrecoGridAtualizarView.as_view()), name='tabela_grid_atualizar'),
    path("tabela/create/", login_required(TabelaPrecoCreate.as_view()), name='tabela_create'),
    path("tabela/replicar/", login_required(ReplicarTabelaPrecoView.as_view()), name='tabela_replicar'),
    path("tabela/modelo-excel/", tabela_modelo_excel, name='tabela_modelo_excel'),
    path("tabela/importar/", tabela_importar_excel, name='tabela_importar_excel'),
    path("tabela/<int:pk>/update/", login_required(TabelaPrecoUpdate.as_view()), name='tabela_update'),

    # Cabecalho
    path("cabecalho/", login_required(CabecalhoList.as_view()), name='cabecalho_list'),
    path("cabecalho/create/", login_required(CabecalhoCreate.as_view()), name='cabecalho_create'),
    path("cabecalho/<int:pk>/update/", login_required(CabecalhoUpdate.as_view()), name='cabecalho_update'),
]
urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)