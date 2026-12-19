"""00:00 = sem marcação: limpa batidas 00:00 já importadas (meses abertos) e recalcula o dia."""
from datetime import time

from django.db import migrations
from django.db.models import Q

CAMPOS = ('entrada', 'saida_intervalo', 'retorno_intervalo', 'saida')


def limpar_meia_noite(apps, schema_editor):
    from escala.ponto import calcular_dia

    RegistroPonto = apps.get_model('escala', 'RegistroPonto')
    FechamentoPonto = apps.get_model('escala', 'FechamentoPonto')
    fechados = set(FechamentoPonto.objects.values_list('funcionario_id', 'ano', 'mes'))
    meia_noite = time(0, 0)
    filtro = Q()
    for c in CAMPOS:
        filtro |= Q(**{c: meia_noite})
    for reg in RegistroPonto.objects.filter(filtro):
        if (reg.funcionario_id, reg.data.year, reg.data.month) in fechados:
            continue
        for c in CAMPOS:
            if getattr(reg, c) == meia_noite:
                setattr(reg, c, None)
        r = calcular_dia([getattr(reg, c) for c in CAMPOS], reg.previsto_min, reg.feriado)
        reg.trabalhado_min, reg.extra_min, reg.falta_min, reg.extra100_min = (
            r['trabalhado'], r['extra'], r['falta'], r['extra100'])
        reg.save()


class Migration(migrations.Migration):
    dependencies = [('escala', '0006_domingo_folga')]
    operations = [migrations.RunPython(limpar_meia_noite, migrations.RunPython.noop)]
