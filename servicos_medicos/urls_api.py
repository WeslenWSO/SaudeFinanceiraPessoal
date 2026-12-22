from django.urls import path, re_path

from . import api_precos

app_name = 'api_precos'

# Tolerante ao endereço que a integração montar: raiz, com/sem barra final e caminhos extras
# (ex.: /api/precos/v1/, /api/precos/v1/precos, /api/precos/v1/precos/buscar) caem na busca de preços.
urlpatterns = [
    path('convenios/', api_precos.convenios, name='convenios'),
    path('convenios', api_precos.convenios),
    path('precos/', api_precos.precos, name='precos'),
    path('', api_precos.precos, name='raiz'),
    re_path(r'^.*$', api_precos.precos),
]
