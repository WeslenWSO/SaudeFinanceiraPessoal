"""Feriado trabalhado passa a contar em dobro no banco de horas (meses abertos são recalculados).
O 'Extra 100% inicial' do saldo de implantação entra em dobro no saldo inicial."""
from django.db import migrations

CAMPOS = ('entrada', 'saida_intervalo', 'retorno_intervalo', 'saida')


def feriado_em_dobro(apps, schema_editor):
    from escala.ponto import FATOR_FERIADO, calcular_dia

    RegistroPonto = apps.get_model('escala', 'RegistroPonto')
    FechamentoPonto = apps.get_model('escala', 'FechamentoPonto')
    Funcionario = apps.get_model('escala', 'Funcionario')
    fechados = set(FechamentoPonto.objects.values_list('funcionario_id', 'ano', 'mes'))
    for reg in RegistroPonto.objects.filter(feriado=True):
        if (reg.funcionario_id, reg.data.year, reg.data.month) in fechados:
            continue
        r = calcular_dia([getattr(reg, c) for c in CAMPOS], reg.previsto_min, True)
        reg.trabalhado_min, reg.extra_min, reg.falta_min, reg.extra100_min = (
            r['trabalhado'], r['extra'], r['falta'], r['extra100'])
        reg.save()
    for f in Funcionario.objects.filter(banco_inicial_100_min__gt=0):
        f.banco_inicial_min += f.banco_inicial_100_min * FATOR_FERIADO
        f.banco_inicial_100_min = 0
        f.save(update_fields=['banco_inicial_min', 'banco_inicial_100_min'])


class Migration(migrations.Migration):
    dependencies = [('escala', '0007_meia_noite_sem_marcacao')]
    operations = [migrations.RunPython(feriado_em_dobro, migrations.RunPython.noop)]
