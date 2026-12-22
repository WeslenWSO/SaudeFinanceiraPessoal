from django.urls import path

from . import api_precos

app_name = 'api_precos'

urlpatterns = [
    path('convenios/', api_precos.convenios, name='convenios'),
    path('precos/', api_precos.precos, name='precos'),
]
