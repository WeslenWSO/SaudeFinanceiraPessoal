from django.contrib import admin

from .models import Funcionario, JornadaDia


class JornadaDiaInline(admin.TabularInline):
    model = JornadaDia
    extra = 0


@admin.register(Funcionario)
class FuncionarioAdmin(admin.ModelAdmin):
    list_display = ('nome', 'setor', 'cargo', 'empresa', 'usuario', 'ativo')
    list_filter = ('empresa', 'ativo', 'setor')
    search_fields = ('nome', 'cargo', 'setor')
    inlines = [JornadaDiaInline]
