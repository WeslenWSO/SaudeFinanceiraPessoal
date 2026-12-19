"""Controle de ponto: cálculo do dia/banco de horas e leitura de Excel ou print (Gemini)."""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime, time, timedelta

TOLERANCIA_DIA_MIN = 10  # CLT art. 58 §1º: até 10 min no dia não conta


# ---------------------------------------------------------------- formatação

def hm(minutos: int | None, sinal: bool = False) -> str:
    """Minutos -> 'H:MM' (aceita mais de 24h). sinal=True mostra +/−."""
    m = int(minutos or 0)
    s = ''
    if sinal and m:
        s = '+' if m > 0 else '−'
    m = abs(m)
    return f'{s}{m // 60}:{m % 60:02d}'


def _min_do_dia(t: time) -> int:
    return t.hour * 60 + t.minute


def _dif(a: time, b: time) -> int:
    d = _min_do_dia(b) - _min_do_dia(a)
    return d + 1440 if d < 0 else d


# ---------------------------------------------------------------- cálculo

def calcular_dia(marcacoes: list[time | None], previsto_min: int, feriado: bool = False) -> dict:
    """
    Trabalhado = soma dos pares de batidas presentes, na ordem (E–S intervalo, volta–S).
    Marcação faltando: conta só os pares completos (ex.: só entrada e início do intervalo).
    Feriado: tudo vira Extra 100% (separado do banco comum).
    Senão: diferença para o previsto com tolerância de 10 min no dia.
    """
    presentes = [m for m in marcacoes if m]
    trabalhado = sum(_dif(presentes[i], presentes[i + 1]) for i in range(0, len(presentes) - 1, 2))
    extra = falta = extra100 = 0
    if feriado:
        extra100 = trabalhado
    else:
        dif = trabalhado - (previsto_min or 0)
        if abs(dif) > TOLERANCIA_DIA_MIN:
            if dif > 0:
                extra = dif
            else:
                falta = -dif
    e, si, ri, s = (list(marcacoes) + [None] * 4)[:4]
    so_entrada_saida = bool(e and s and not si and not ri)
    incompleta = 0 < len(presentes) < 4 and not so_entrada_saida and not feriado
    return {'trabalhado': trabalhado, 'extra': extra, 'falta': falta, 'extra100': extra100,
            'incompleta': incompleta}


# ---------------------------------------------------------------- conversões

def para_hora(valor) -> time | None:
    """Célula -> time. Aceita time, datetime, timedelta, número Excel (fração do dia) e '07:58'."""
    if valor is None or valor == '':
        return None
    if isinstance(valor, datetime):
        return valor.time().replace(second=0, microsecond=0)
    if isinstance(valor, time):
        return valor.replace(second=0, microsecond=0)
    if isinstance(valor, timedelta):
        m = int(valor.total_seconds() // 60) % 1440
        return time(m // 60, m % 60)
    if isinstance(valor, (int, float)) and 0 <= valor < 1:
        m = round(valor * 1440) % 1440
        return time(m // 60, m % 60)
    m = re.search(r'(\d{1,2})[:h](\d{2})', str(valor))
    if m and int(m.group(1)) < 24:
        return time(int(m.group(1)), int(m.group(2)))
    return None  # 'Faltando', vazio etc.


def para_minutos(valor) -> int:
    """Duração -> minutos. Aceita '8:00', timedelta, time (até 23:59) e fração do dia."""
    if valor is None or valor == '':
        return 0
    if isinstance(valor, timedelta):
        return int(valor.total_seconds() // 60)
    if isinstance(valor, datetime):
        valor = valor.time()
    if isinstance(valor, time):
        return valor.hour * 60 + valor.minute
    if isinstance(valor, (int, float)):
        return round(valor * 1440)
    m = re.search(r'(\d{1,3}):(\d{2})', str(valor))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else 0


def para_data(valor) -> date | None:
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    iso = re.search(r'(\d{4})-(\d{2})-(\d{2})', str(valor or ''))
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None
    m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{2,4})', str(valor or ''))
    if not m:
        return None
    d, mes, a = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if a < 100:
        a += 2000
    try:
        return date(a, mes, d)
    except ValueError:
        return None


def _norm(texto) -> str:
    t = unicodedata.normalize('NFKD', str(texto or '')).encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9%]+', ' ', t).strip()


def _eh_feriado(obs: str, extra100_planilha: int) -> bool:
    return extra100_planilha > 0 or 'feriado' in _norm(obs)


def montar_linha(data_, marcacoes, previsto_min, obs='', extra100_planilha=0) -> dict:
    feriado = _eh_feriado(obs, extra100_planilha)
    calc = calcular_dia(marcacoes, previsto_min, feriado)
    return {
        'data': data_, 'marcacoes': marcacoes, 'previsto': previsto_min,
        'feriado': feriado, 'observacao': (obs or '').strip()[:200], **calc,
    }


# ---------------------------------------------------------------- Excel

_COLUNAS = {
    'dia': ('dia',),
    'entrada': ('entrada',),
    'saida_intervalo': ('inicio do interval', 'inicio interval', 'saida interval', 'saida almoco'),
    'retorno_intervalo': ('volta do interval', 'volta interval', 'retorno'),
    'saida': ('saida',),
    'previsto': ('jornada previst', 'previst'),
    'extra100': ('extra 100',),
    'obs': ('observ',),
}


def _mapear_cabecalho(celulas) -> dict[str, int] | None:
    nomes = [_norm(c) for c in celulas]
    mapa: dict[str, int] = {}
    for campo, chaves in _COLUNAS.items():
        for i, n in enumerate(nomes):
            if i in mapa.values() or not n:
                continue
            if campo == 'dia' and n.startswith('dia da'):
                continue
            if campo == 'saida' and 'interval' in n:
                continue
            if any(n.startswith(k) for k in chaves):
                mapa[campo] = i
                break
    return mapa if {'dia', 'entrada', 'saida'} <= mapa.keys() else None


def ler_excel(arquivo) -> dict:
    """Lê o espelho de ponto (.xlsx). Retorna {'nome': str, 'linhas': [...]}."""
    from openpyxl import load_workbook

    wb = load_workbook(arquivo, data_only=True, read_only=True)
    ws = wb.active
    nome = ''
    mapa = None
    linhas: list[dict] = []
    for row in ws.iter_rows(values_only=True):
        if mapa is None:
            texto = ' '.join(str(c) for c in row if c)
            if not nome and ('espelho' in _norm(texto) or 'frequencia' in _norm(texto)):
                partes = re.split(r'\s[—–-]\s', texto, maxsplit=1)
                nome = partes[1].strip(' .…') if len(partes) > 1 else ''
            mapa = _mapear_cabecalho(row)
            continue
        dia = para_data(row[mapa['dia']] if mapa['dia'] < len(row) else None)
        if not dia:
            continue
        cel = lambda k: row[mapa[k]] if k in mapa and mapa[k] < len(row) else None  # noqa: E731
        marc = [para_hora(cel(k)) for k in ('entrada', 'saida_intervalo', 'retorno_intervalo', 'saida')]
        linhas.append(montar_linha(dia, marc, para_minutos(cel('previsto')), str(cel('obs') or ''),
                                   para_minutos(cel('extra100'))))
    wb.close()
    if mapa is None:
        raise ValueError('Não encontrei o cabeçalho (Dia, Entrada, Saída…) na planilha.')
    return {'nome': nome, 'linhas': linhas}


# ---------------------------------------------------------------- Print (Gemini)

_PROMPT_IMAGEM = """Esta imagem é um espelho de ponto (controle de frequência) brasileiro.
Extraia TODAS as linhas de dias da tabela. Responda só JSON:
{"nome": "nome do funcionário se aparecer, senão vazio",
 "linhas": [{"dia": "DD/MM/AAAA", "entrada": "HH:MM", "inicio_intervalo": "HH:MM",
   "volta_intervalo": "HH:MM", "saida": "HH:MM", "jornada_prevista": "H:MM",
   "extra_100": "H:MM", "observacoes": "texto"}]}
Use "" para célula vazia ou com texto como "Faltando". Não invente valores; não inclua a linha de total."""


def ler_imagem(conteudo: bytes) -> dict:
    """Lê o print com a IA Gemini (mesma chave do sistema). Sempre conferir antes de salvar."""
    import io

    import google.generativeai as genai
    from PIL import Image

    from SaudeFinanceira.gemini_config import get_gemini_api_key, get_gemini_model

    chave = get_gemini_api_key()
    if not chave:
        raise ValueError('Chave da IA Gemini não configurada; importe pelo Excel.')
    genai.configure(api_key=chave)
    modelo = genai.GenerativeModel(get_gemini_model())
    resp = modelo.generate_content(
        [_PROMPT_IMAGEM, Image.open(io.BytesIO(conteudo))],
        generation_config=genai.GenerationConfig(response_mime_type='application/json', temperature=0),
    )
    dados = json.loads(resp.text)
    linhas = []
    for r in dados.get('linhas', []):
        dia = para_data(r.get('dia'))
        if not dia:
            continue
        marc = [para_hora(r.get(k)) for k in ('entrada', 'inicio_intervalo', 'volta_intervalo', 'saida')]
        linhas.append(montar_linha(dia, marc, para_minutos(r.get('jornada_prevista')),
                                   r.get('observacoes') or '', para_minutos(r.get('extra_100'))))
    return {'nome': (dados.get('nome') or '').strip(), 'linhas': linhas}


# ---------------------------------------------------------------- resumo

def resumo(registros) -> dict:
    regs = list(registros)
    extra = sum(r.extra_min for r in regs)
    falta = sum(r.falta_min for r in regs)
    return {
        'dias': sum(1 for r in regs if r.trabalhado_min),
        'trabalhado': sum(r.trabalhado_min for r in regs),
        'previsto': sum(r.previsto_min for r in regs if not r.feriado),
        'extra': extra, 'falta': falta, 'saldo': extra - falta,
        'extra100': sum(r.extra100_min for r in regs),
    }


# ---------------------------------------------------------------- banco de horas com fechamentos

def banco_ate(funcionario, ano: int, mes: int, incluir_fechamento_do_mes: bool = True) -> dict:
    """
    Banco de horas acumulado até o fim do mês informado:
    soma (Extra + − Extra −) de todos os dias até lá, menos o que foi pago/descontado nos fechamentos.
    Extra 100% acumula à parte, menos o que já foi pago.
    """
    import calendar as _cal

    from django.db.models import Q, Sum

    from .models import FechamentoPonto, RegistroPonto

    fim = date(ano, mes, _cal.monthrange(ano, mes)[1])
    r = RegistroPonto.objects.filter(funcionario=funcionario, data__lte=fim).aggregate(
        e=Sum('extra_min'), f=Sum('falta_min'), e100=Sum('extra100_min'))
    filtro = Q(ano__lt=ano) | Q(ano=ano, mes__lt=mes)
    if incluir_fechamento_do_mes:
        filtro |= Q(ano=ano, mes=mes)
    aj = FechamentoPonto.objects.filter(filtro, funcionario=funcionario).aggregate(
        a=Sum('ajuste_min'), a100=Sum('ajuste100_min'))
    return {
        'saldo': (r['e'] or 0) - (r['f'] or 0) - (aj['a'] or 0),
        'extra100': (r['e100'] or 0) - (aj['a100'] or 0),
    }
