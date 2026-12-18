from django.urls import path

from . import views

app_name = 'escala'

urlpatterns = [
    path('', views.escala_semanal, name='semanal'),
    path('minha/', views.minha_escala, name='minha_escala'),
    path('funcionarios/novo/', views.funcionario_form, name='funcionario_create'),
    path('funcionarios/<int:pk>/', views.funcionario_form, name='funcionario_update'),
]
