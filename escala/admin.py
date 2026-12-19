from django.contrib import admin

from .models import FechamentoPonto, Funcionario, JornadaDia, RegistroPonto


@admin.register(RegistroPonto)
class RegistroPontoAdmin(admin.ModelAdmin):
    list_display = ('data', 'funcionario', 'entrada', 'saida', 'trabalhado_min', 'extra_min', 'falta_min', 'feriado')
    list_filter = ('feriado', 'origem', 'funcionario__empresa')
    search_fields = ('funcionario__nome',)
    date_hierarchy = 'data'


class JornadaDiaInline(admin.TabularInline):
    model = JornadaDia
    extra = 0


@admin.register(Funcionario)
class FuncionarioAdmin(admin.ModelAdmin):
    list_display = ('nome', 'setor', 'cargo', 'empresa', 'usuario', 'ativo')
    list_filter = ('empresa', 'ativo', 'setor')
    search_fields = ('nome', 'cargo', 'setor')
    inlines = [JornadaDiaInline]


@admin.register(FechamentoPonto)
class FechamentoPontoAdmin(admin.ModelAdmin):
    list_display = ('funcionario', 'mes', 'ano', 'acao', 'saldo_anterior_min', 'saldo_mes_min', 'ajuste_min', 'fechado_em')
    list_filter = ('acao', 'ano', 'funcionario__empresa')
