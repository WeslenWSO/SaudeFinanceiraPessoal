from django.db import migrations, models


def reclassificar_grupo_400_estorno(apps, schema_editor):
    Categoria = apps.get_model('categoria', 'Categoria')
    for cat in Categoria.objects.all():
        grupo = (cat.grupo or '').strip().upper().replace(',', '.')
        classif = (cat.classificacao or '').strip().upper().replace(',', '.')
        if grupo.startswith('4.00') or classif.startswith('4.00'):
            if cat.tipo in ('R', 'D'):
                cat.tipo = 'T'
                cat.save(update_fields=['tipo'])


class Migration(migrations.Migration):

    dependencies = [
        ('categoria', '0013_categoria_tipo_emprestimo'),
    ]

    operations = [
        migrations.AlterField(
            model_name='categoria',
            name='tipo',
            field=models.CharField(
                choices=[
                    ('R', 'RECEITA'),
                    ('T', 'ESTORNO DE RECEITA'),
                    ('D', 'DESPESAS'),
                    ('I', 'INVESTIMENTO'),
                    ('L', 'DISTRIBUICAO DE LUCRO'),
                    ('E', 'EMPRÉSTIMOS'),
                ],
                default='D',
                max_length=1,
                verbose_name='Tipo',
            ),
        ),
        migrations.RunPython(reclassificar_grupo_400_estorno, migrations.RunPython.noop),
    ]