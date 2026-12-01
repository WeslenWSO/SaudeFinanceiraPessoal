from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('dashboard', '0005_vendas_ca_conta_azul'),
    ]

    operations = [
        migrations.AddField(
            model_name='contaazulconfig',
            name='sync_msg_em',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='contaazulconfig',
            name='sync_msg_nivel',
            field=models.CharField(blank=True, default='', max_length=12),
        ),
        migrations.AddField(
            model_name='contaazulconfig',
            name='sync_msg_texto',
            field=models.TextField(blank=True, default=''),
        ),
    ]