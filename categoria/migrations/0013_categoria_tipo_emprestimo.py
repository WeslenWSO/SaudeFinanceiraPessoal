from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('categoria', '0012_alter_categoria_grupo'),
    ]

    operations = [
        migrations.AlterField(
            model_name='categoria',
            name='tipo',
            field=models.CharField(
                choices=[
                    ('R', 'RECEITA'),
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
    ]