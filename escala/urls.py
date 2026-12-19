from django.urls import path

from . import views, views_ponto

app_name = 'escala'

urlpatterns = [
    path('', views.escala_semanal, name='semanal'),
    path('mes/', views.escala_mensal, name='mensal'),
    path('ponto/', views_ponto.ponto_resumo, name='ponto_resumo'),
    path('ponto/importar/', views_ponto.ponto_importar, name='ponto_importar'),
    path('ponto/conferir/', views_ponto.ponto_conferir, name='ponto_conferir'),
    path('ponto/cancelar/', views_ponto.ponto_cancelar, name='ponto_cancelar'),
    path('ponto/modelo/', views_ponto.ponto_modelo, name='ponto_modelo'),
    path('ponto/saldo-inicial/', views_ponto.ponto_saldo_inicial, name='ponto_saldo_inicial'),
    path('ponto/<int:funcionario>/<int:ano>/<int:mes>/', views_ponto.ponto_espelho, name='ponto_espelho'),
    path('ponto/<int:funcionario>/dia/<str:data>/', views_ponto.ponto_dia, name='ponto_dia'),
    path('ponto/<int:funcionario>/<int:ano>/<int:mes>/fechar/', views_ponto.ponto_fechar, name='ponto_fechar'),
    path('ponto/<int:funcionario>/<int:ano>/<int:mes>/reabrir/', views_ponto.ponto_reabrir, name='ponto_reabrir'),
    path('minha/', views.minha_escala, name='minha_escala'),
    path('funcionarios/novo/', views.funcionario_form, name='funcionario_create'),
    path('funcionarios/<int:pk>/', views.funcionario_form, name='funcionario_update'),
]
