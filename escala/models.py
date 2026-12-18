from datetime import datetime, timedelta

from django.conf import settings
from django.db import models

from empresa.models import Empresa

DIAS_SEMANA = [
    (0, 'Segunda'), (1, 'Terça'), (2, 'Quarta'), (3, 'Quinta'),
    (4, 'Sexta'), (5, 'Sábado'), (6, 'Domingo'),
]


def _minutos(inicio, fim) -> int:
    if not inicio or not fim:
        return 0
    base = datetime(2000, 1, 1)
    ini = datetime.combine(base, inicio)
    fi = datetime.combine(base, fim)
    if fi < ini:  # vira a meia-noite
        fi += timedelta(days=1)
    return int((fi - ini).total_seconds() // 60)


def formatar_minutos(total: int) -> str:
    if not total:
        return ''
    return f'{total // 60:02d}:{total % 60:02d}'


class Funcionario(models.Model):
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, verbose_name='Empresa')
    nome = models.CharField('Nome', max_length=120)
    setor = models.CharField('Setor', max_length=80, blank=True, help_text='Ex.: RECEPÇÃO')
    cargo = models.CharField('Cargo', max_length=80, blank=True)
    telefone = models.CharField('Telefone', max_length=30, blank=True)
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='funcionarios_escala',
        verbose_name='Usuário de login',
        help_text='Opcional. Vinculado, o funcionário vê a própria escala em «Minha escala».',
    )
    ativo = models.BooleanField('Ativo', default=True)

    class Meta:
        verbose_name = 'Funcionário'
        verbose_name_plural = 'Funcionários'
        ordering = ['setor', 'nome']

    def __str__(self):
        return self.nome

    def jornada_por_dia(self) -> dict[int, 'JornadaDia']:
        return {j.dia_semana: j for j in self.jornadas.all()}

    def minutos_semana(self) -> int:
        return sum(j.minutos for j in self.jornadas.all())


class JornadaDia(models.Model):
    """Horário previsto do funcionário num dia da semana (4 marcações, como no Excel)."""

    funcionario = models.ForeignKey(Funcionario, on_delete=models.CASCADE, related_name='jornadas')
    dia_semana = models.PositiveSmallIntegerField('Dia da semana', choices=DIAS_SEMANA)
    local = models.CharField(
        'Local', max_length=80, blank=True,
        help_text='Onde o funcionário fica no dia. Ex.: ELETROS, RECEPÇÃO+ENFERMARIA',
    )
    entrada = models.TimeField('Entrada', null=True, blank=True)
    saida_intervalo = models.TimeField('Saída intervalo', null=True, blank=True)
    retorno_intervalo = models.TimeField('Retorno intervalo', null=True, blank=True)
    saida = models.TimeField('Saída', null=True, blank=True)

    class Meta:
        verbose_name = 'Jornada do dia'
        verbose_name_plural = 'Jornadas'
        ordering = ['funcionario', 'dia_semana']
        constraints = [
            models.UniqueConstraint(fields=['funcionario', 'dia_semana'], name='escala_jornada_dia_unica'),
        ]

    def __str__(self):
        return f'{self.funcionario} — {self.get_dia_semana_display()}'

    @property
    def minutos(self) -> int:
        if self.saida_intervalo and self.retorno_intervalo:
            return _minutos(self.entrada, self.saida_intervalo) + _minutos(self.retorno_intervalo, self.saida)
        return _minutos(self.entrada, self.saida)

    @property
    def total(self) -> str:
        return formatar_minutos(self.minutos)

    @property
    def marcacoes(self) -> list:
        return [self.entrada, self.saida_intervalo, self.retorno_intervalo, self.saida]
