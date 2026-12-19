"""Domingo é folga: zera a jornada prevista dos domingos já importados (exceto quem tem escala no domingo
e meses já fechados) e recalcula extra/falta do dia."""
from django.db import migrations


def zerar_domingos(apps, schema_editor):
    from escala.ponto import calcular_dia

    RegistroPonto = apps.get_model('escala', 'RegistroPonto')
    JornadaDia = apps.get_model('escala', 'JornadaDia')
    FechamentoPonto = apps.get_model('escala', 'FechamentoPonto')

    trabalham_domingo = set(JornadaDia.objects.filter(dia_semana=6).values_list('funcionario_id', flat=True))
    fechados = set(FechamentoPonto.objects.values_list('funcionario_id', 'ano', 'mes'))
    for reg in RegistroPonto.objects.filter(data__week_day=1, previsto_min__gt=0):  # 1 = domingo
        if reg.funcionario_id in trabalham_domingo:
            continue
        if (reg.funcionario_id, reg.data.year, reg.data.month) in fechados:
            continue
        reg.previsto_min = 0
        c = calcular_dia([reg.entrada, reg.saida_intervalo, reg.retorno_intervalo, reg.saida], 0, reg.feriado)
        reg.trabalhado_min, reg.extra_min, reg.falta_min, reg.extra100_min = (
            c['trabalhado'], c['extra'], c['falta'], c['extra100'])
        reg.save(update_fields=['previsto_min', 'trabalhado_min', 'extra_min', 'falta_min', 'extra100_min'])


class Migration(migrations.Migration):
    dependencies = [('escala', '0005_saldo_inicial_banco')]
    operations = [migrations.RunPython(zerar_domingos, migrations.RunPython.noop)]
