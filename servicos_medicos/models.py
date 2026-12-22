from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from empresa.models import Empresa

class Convenio(models.Model):
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, verbose_name='Empresa', null=True, blank=True)
    nome = models.CharField(verbose_name='Nome do Convênio', max_length=100)
    dia_fechamento = models.PositiveSmallIntegerField(
        verbose_name='Dia para fechamento',
        validators=[MinValueValidator(1), MaxValueValidator(31)],
        null=True,
        blank=True,
        help_text='Dia do mês para fechamento do convênio (1 a 31).',
    )
    dia_abertura = models.PositiveSmallIntegerField(
        verbose_name='Dia para abertura',
        validators=[MinValueValidator(1), MaxValueValidator(31)],
        null=True,
        blank=True,
        help_text='Dia do mês para abertura do convênio (1 a 31).',
    )
    observacao = models.TextField(
        verbose_name='Observação',
        blank=True,
        default='',
        help_text='Particularidades e regras específicas deste convênio.',
    )
    aliquota_iss_ap = models.DecimalField(
        verbose_name='ISS apuração (%)',
        max_digits=5,
        decimal_places=2,
        default=0,
    )
    aliquota_pis_ap = models.DecimalField(
        verbose_name='PIS apuração (%)',
        max_digits=5,
        decimal_places=2,
        default=0,
    )
    aliquota_cofins_ap = models.DecimalField(
        verbose_name='COFINS apuração (%)',
        max_digits=5,
        decimal_places=2,
        default=0,
    )
    aliquota_csll_ap = models.DecimalField(
        verbose_name='CSLL apuração (%)',
        max_digits=5,
        decimal_places=2,
        default=0,
    )
    aliquota_irpj_ap = models.DecimalField(
        verbose_name='IRPJ apuração (%)',
        max_digits=5,
        decimal_places=2,
        default=0,
    )

    class Meta:
        verbose_name = 'Convênio'
        verbose_name_plural = 'Convênios'
        ordering = ['nome']

    def __str__(self):
        return self.nome

class ServicosMedicos(models.Model):
    PORTE_CHOICES = [
        (0, '0'),
        (1, '1'),
        (2, '2'),
        (3, '3'),
        (4, '4'),
        (5, '5'),
        (6, '6'),
    ]
    codigo = models.CharField(verbose_name='Código', max_length=20, unique=True)
    servicos = models.CharField(verbose_name='Serviços', max_length=200)
    porte_anestesico = models.IntegerField(verbose_name='Porte Anestésico', choices=PORTE_CHOICES, blank=True, null=True)

    class Meta:
        verbose_name = 'Serviço Médico'
        verbose_name_plural = 'Serviços Médicos'
        ordering = ['codigo']

    def __str__(self):
        return f"{self.codigo} - {self.servicos}"

class TabelaPreco(models.Model):
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, verbose_name='Empresa')
    convenio = models.ForeignKey(Convenio, on_delete=models.CASCADE, verbose_name='Convênio')
    cabecalho = models.ForeignKey('Cabecalho', on_delete=models.CASCADE, verbose_name='Cabeçalho', null=True, blank=True)
    codigo_servico = models.ForeignKey(ServicosMedicos, on_delete=models.CASCADE, verbose_name='Código do Serviço')
    preco_apartamento = models.DecimalField(verbose_name='Preço sem Contraste', max_digits=10, decimal_places=2)
    preco_enfermaria = models.DecimalField(verbose_name='Preço com Contraste', max_digits=10, decimal_places=2)

    class Meta:
        verbose_name = 'Tabela de Preço'
        verbose_name_plural = 'Tabelas de Preço'
        ordering = ['empresa', 'convenio', 'cabecalho', 'codigo_servico']
        unique_together = ['empresa', 'convenio', 'cabecalho', 'codigo_servico']

    def __str__(self):
        cabecalho_nome = self.cabecalho.nome_tabela if self.cabecalho else "Sem Cabeçalho"
        return cabecalho_nome


class Cabecalho(models.Model):
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, verbose_name='Empresa')
    convenio = models.ForeignKey(Convenio, on_delete=models.CASCADE, verbose_name='Convênio')
    nome_tabela = models.CharField(verbose_name='Nome da Tabela', max_length=100)

    class Meta:
        verbose_name = 'Cabeçalho'
        verbose_name_plural = 'Cabeçalhos'
        ordering = ['empresa', 'convenio', 'nome_tabela']

    def __str__(self):
        return f"{self.empresa} - {self.convenio} - {self.nome_tabela}"


class ChaveApiPrecos(models.Model):
    """Chave de acesso à API (só leitura) da tabela de preços. Guarda apenas o hash da chave."""

    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, verbose_name='Empresa')
    nome = models.CharField('Nome / uso', max_length=100, help_text='Ex.: Agente de atendimento')
    prefixo = models.CharField('Início da chave', max_length=16)
    hash = models.CharField(max_length=64, unique=True)
    ativa = models.BooleanField('Ativa', default=True)
    criada_em = models.DateTimeField(auto_now_add=True)
    criada_por = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    ultimo_uso = models.DateTimeField('Último uso', null=True, blank=True)

    class Meta:
        verbose_name = 'Chave da API de preços'
        verbose_name_plural = 'Chaves da API de preços'
        ordering = ['-criada_em']

    def __str__(self):
        return f'{self.nome} ({self.prefixo}…)'

    @staticmethod
    def gerar_hash(chave: str) -> str:
        import hashlib

        return hashlib.sha256((chave or '').encode()).hexdigest()

    @classmethod
    def criar(cls, empresa, nome: str, usuario=None) -> tuple['ChaveApiPrecos', str]:
        """Cria a chave e devolve (registro, chave em texto) — o texto só existe neste momento."""
        import secrets

        chave = 'sfp_' + secrets.token_urlsafe(32)
        obj = cls.objects.create(empresa=empresa, nome=nome[:100], prefixo=chave[:12],
                                 hash=cls.gerar_hash(chave), criada_por=usuario)
        return obj, chave
