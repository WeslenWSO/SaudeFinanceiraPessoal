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
    # Saldo de implantação do banco de horas (o que o funcionário já tinha antes de usar o sistema)
    banco_inicial_ref = models.DateField(
        'Saldo inicial a partir de', null=True, blank=True,
        help_text='1º dia do mês em que o saldo inicial entra. Ponto anterior a esta data não conta no banco.',
    )
    banco_inicial_min = models.IntegerField('Saldo inicial do banco (min)', default=0)
    banco_inicial_100_min = models.PositiveIntegerField('Extra 100% inicial (min)', default=0)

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
    def local_exibicao(self) -> str:
        """Permite quebrar a linha depois do «+» (ex.: RECEPCAO+ / ENFERMARIA)."""
        return (self.local or '').replace('+', '+\u200b')

    @property
    def total(self) -> str:
        return formatar_minutos(self.minutos)

    @property
    def marcacoes(self) -> list:
        return [self.entrada, self.saida_intervalo, self.retorno_intervalo, self.saida]


class RegistroPonto(models.Model):
    """Um dia do espelho de ponto (importado de Excel/print ou ajustado à mão)."""

    ORIGENS = [('excel', 'Excel'), ('imagem', 'Print'), ('manual', 'Manual')]

    funcionario = models.ForeignKey(Funcionario, on_delete=models.CASCADE, related_name='pontos')
    data = models.DateField('Dia', db_index=True)
    entrada = models.TimeField('Entrada', null=True, blank=True)
    saida_intervalo = models.TimeField('Início do intervalo', null=True, blank=True)
    retorno_intervalo = models.TimeField('Volta do intervalo', null=True, blank=True)
    saida = models.TimeField('Saída', null=True, blank=True)
    previsto_min = models.PositiveIntegerField('Jornada prevista (min)', default=0)
    trabalhado_min = models.PositiveIntegerField('Trabalhado (min)', default=0)
    extra_min = models.PositiveIntegerField('Extra + (min)', default=0)
    falta_min = models.PositiveIntegerField('Extra − (min)', default=0)
    extra100_min = models.PositiveIntegerField('Extra 100% (min)', default=0)
    feriado = models.BooleanField('Feriado', default=False)
    observacao = models.CharField('Observações', max_length=200, blank=True)
    origem = models.CharField(max_length=10, choices=ORIGENS, default='excel')
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Registro de ponto'
        verbose_name_plural = 'Registros de ponto'
        ordering = ['funcionario', 'data']
        constraints = [
            models.UniqueConstraint(fields=['funcionario', 'data'], name='escala_ponto_funcionario_data_unico'),
        ]

    def __str__(self):
        return f'{self.funcionario} {self.data:%d/%m/%Y}'

    @property
    def marcacoes(self) -> list:
        return [self.entrada, self.saida_intervalo, self.retorno_intervalo, self.saida]

    @property
    def saldo_min(self) -> int:
        return self.extra_min - self.falta_min

    def recalcular(self):
        from .ponto import calcular_dia

        r = calcular_dia(self.marcacoes, self.previsto_min, self.feriado)
        self.trabalhado_min = r['trabalhado']
        self.extra_min = r['extra']
        self.falta_min = r['falta']
        self.extra100_min = r['extra100']


class FechamentoPonto(models.Model):
    """Fechamento do mês: paga (zera) o saldo do banco de horas ou mantém para compensar em folga."""

    PAGAR = 'pagar'
    MANTER = 'manter'
    ACOES = [(PAGAR, 'Pagar e zerar o saldo'), (MANTER, 'Manter no banco (compensar em folga)')]

    funcionario = models.ForeignKey(Funcionario, on_delete=models.CASCADE, related_name='fechamentos')
    ano = models.PositiveSmallIntegerField()
    mes = models.PositiveSmallIntegerField()
    acao = models.CharField('Ação', max_length=10, choices=ACOES)
    saldo_anterior_min = models.IntegerField('Saldo anterior (min)', default=0)
    saldo_mes_min = models.IntegerField('Saldo do mês (min)', default=0)
    ajuste_min = models.IntegerField(
        'Pago/descontado (min)', default=0,
        help_text='Positivo = horas pagas; negativo = horas descontadas. Sai do banco.',
    )
    extra100_mes_min = models.PositiveIntegerField('Extra 100% do mês (min)', default=0)
    ajuste100_min = models.PositiveIntegerField('Extra 100% pago (min)', default=0)
    observacao = models.CharField('Observação', max_length=200, blank=True)
    fechado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    fechado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Fechamento do ponto'
        verbose_name_plural = 'Fechamentos do ponto'
        ordering = ['-ano', '-mes', 'funcionario__nome']
        constraints = [
            models.UniqueConstraint(fields=['funcionario', 'ano', 'mes'], name='escala_fechamento_unico'),
        ]

    def __str__(self):
        return f'{self.funcionario} {self.mes:02d}/{self.ano} — {self.get_acao_display()}'

    @property
    def saldo_final_min(self) -> int:
        return self.saldo_anterior_min + self.saldo_mes_min - self.ajuste_min
