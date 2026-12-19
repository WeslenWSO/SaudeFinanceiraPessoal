"""Controle de ponto: cálculo do dia/banco de horas e leitura de Excel ou print (Gemini)."""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime, time, timedelta

TOLERANCIA_DIA_MIN = 10
FATOR_FERIADO = 2  # feriado trabalhado conta em dobro no banco de horas  # CLT art. 58 §1º: até 10 min no dia não conta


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
    Feriado: as horas trabalhadas entram em dobro no banco (Extra + = trabalhado × 2);
    extra100 guarda as horas trabalhadas no feriado, só para informação.
    Senão: diferença para o previsto com tolerância de 10 min no dia.
    """
    presentes = [m for m in marcacoes if m]
    trabalhado = sum(_dif(presentes[i], presentes[i + 1]) for i in range(0, len(presentes) - 1, 2))
    extra = falta = extra100 = 0
    if feriado:
        extra100 = trabalhado
        extra = trabalhado * FATOR_FERIADO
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
    """Célula -> time. 00:00 conta como sem marcação (é o que os sistemas de ponto mostram no dia vazio)."""
    t = _para_hora_bruta(valor)
    return None if t == time(0, 0) else t


def _para_hora_bruta(valor) -> time | None:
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
    regs = RegistroPonto.objects.filter(funcionario=funcionario, data__lte=fim)
    filtro = Q(ano__lt=ano) | Q(ano=ano, mes__lt=mes)
    if incluir_fechamento_do_mes:
        filtro |= Q(ano=ano, mes=mes)
    fechs = FechamentoPonto.objects.filter(filtro, funcionario=funcionario)
    inicial = inicial100 = 0
    ref = funcionario.banco_inicial_ref
    if ref:  # saldo de implantação substitui tudo o que veio antes dele
        if ref > fim:
            return {'saldo': 0, 'extra100': 0}
        regs = regs.filter(data__gte=ref)
        fechs = fechs.filter(Q(ano__gt=ref.year) | Q(ano=ref.year, mes__gte=ref.month))
        inicial = funcionario.banco_inicial_min + funcionario.banco_inicial_100_min * FATOR_FERIADO
    r = regs.aggregate(e=Sum('extra_min'), f=Sum('falta_min'), e100=Sum('extra100_min'))
    aj = fechs.aggregate(a=Sum('ajuste_min'), a100=Sum('ajuste100_min'))
    return {
        'saldo': inicial + (r['e'] or 0) - (r['f'] or 0) - (aj['a'] or 0),
        'extra100': inicial100 + (r['e100'] or 0) - (aj['a100'] or 0),
    }


def para_minutos_sinal(valor) -> int:
    """'-12:30' -> -750 ; '+5:00' ou '5:00' -> 300 ; '' -> 0."""
    texto = str(valor or '').strip().replace('−', '-')
    return -para_minutos(texto) if texto.startswith('-') else para_minutos(texto)


# ---------------------------------------------------------------- feriados nacionais

def _pascoa(ano: int) -> date:
    a, b, c = ano % 19, ano // 100, ano % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    mes = (h + l_ - 7 * m + 114) // 31
    dia = (h + l_ - 7 * m + 114) % 31 + 1
    return date(ano, mes, dia)


def feriados_nacionais(ano: int) -> dict[date, str]:
    """Feriados nacionais (lei federal), inclusive Sexta-feira Santa; Carnaval e Corpus Christi ficam de fora (ponto facultativo)."""
    fixos = {
        (1, 1): 'Confraternização Universal', (4, 21): 'Tiradentes', (5, 1): 'Dia do Trabalho',
        (9, 7): 'Independência', (10, 12): 'Nossa Senhora Aparecida', (11, 2): 'Finados',
        (11, 15): 'Proclamação da República', (11, 20): 'Consciência Negra', (12, 25): 'Natal',
    }
    r = {date(ano, m, d): n for (m, d), n in fixos.items()}
    r[_pascoa(ano) - timedelta(days=2)] = 'Sexta-feira Santa'
    return r


# ---------------------------------------------------------------- texto colado

def ler_texto(texto: str) -> dict:
    """
    Lê linhas copiadas do sistema de ponto (colunas separadas por TAB):
    Dia | Dia da semana | Jornada | Entrada | Início intervalo | Volta intervalo | Saída [| Trabalhada | Prevista | ... | Obs].
    'Faltando' ou vazio = sem marcação. Previsto ausente fica None (vem da escala na importação).
    """
    linhas = []
    for bruta in (texto or '').splitlines():
        if not bruta.strip():
            continue
        campos = bruta.split('\t') if '\t' in bruta else re.split(r'\s{2,}', bruta.strip())
        dia = para_data(campos[0]) if campos else None
        if not dia:
            continue
        if '\t' in bruta and len(campos) >= 4:
            marc_cels = (campos[3:7] + [''] * 4)[:4]
            previsto = para_minutos(campos[8]) if len(campos) > 8 and campos[8].strip() else None
            obs = campos[12].strip() if len(campos) > 12 else ''
        else:  # sem TAB: pega os horários na ordem (perde a posição dos 'Faltando')
            horas = re.findall(r'\b\d{1,2}:\d{2}\b', bruta)
            marc_cels, previsto, obs = (horas + [''] * 4)[:4], None, ''
        marc = [para_hora(c) for c in marc_cels]
        feriado_nome = feriados_nacionais(dia.year).get(dia)
        if feriado_nome and not obs:
            obs = f'Feriado — {feriado_nome}'
        nomes = ('entrada', 'saída intervalo', 'volta intervalo', 'saída')
        faltando = [n for n, c in zip(nomes, marc_cels) if 'faltando' in _norm(c)]
        if faltando and any(marc):  # batidas incompletas (dia todo 'Faltando' = não trabalhou)
            obs = (obs + ' · ' if obs else '') + 'Faltando: ' + ', '.join(faltando)
        linha = montar_linha(dia, marc, previsto or 0, obs)
        linha['previsto'] = previsto  # None = completar pela escala
        linhas.append(linha)
    return {'nome': '', 'linhas': linhas}


# ---------------------------------------------------------------- planilha modelo

def gerar_modelo(nome: str, ano: int, mes: int, previsto_por_dia: dict[int, int] | None = None) -> bytes:
    """Planilha .xlsx no formato que o importador lê: um dia por linha, horários a preencher."""
    import calendar as _cal
    import io

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    semana = ['Segunda', 'Terça', 'Quarta', 'Quinta', 'Sexta', 'Sábado', 'Domingo']
    previsto_por_dia = previsto_por_dia or {}
    feriados = feriados_nacionais(ano)

    wb = Workbook()
    ws = wb.active
    ws.title = f'{mes:02d}-{ano}'
    ws['A1'] = f'Espelho de Ponto — {nome or "NOME DO FUNCIONÁRIO"}'
    ws['A1'].font = Font(bold=True, size=14)
    ws['A2'] = ('Preencha os horários como 07:30. Deixe em branco o que não houve. '
                'Jornada prevista = horas que deveria trabalhar no dia (0:00 em folga/domingo). '
                'Feriado trabalhado: escreva "feriado" em Observações.')
    ws['A2'].font = Font(italic=True, color='666666', size=9)
    ws.merge_cells('A2:H2')
    ws['A2'].alignment = Alignment(wrap_text=True, vertical='top')
    ws.row_dimensions[2].height = 30

    cab = ['Dia', 'Dia da Semana', 'Entrada', 'Início do Intervalo', 'Volta do Intervalo', 'Saída',
           'Jornada Prevista', 'Observações']
    ws.append([])
    ws.append(cab)
    linha_cab = 4
    fundo = PatternFill('solid', fgColor='1F2D44')
    fino = Side(style='thin', color='BFBFBF')
    for c in ws[linha_cab]:
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = fundo
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    ws.row_dimensions[linha_cab].height = 30

    cinza = PatternFill('solid', fgColor='F2F2F2')
    rosa = PatternFill('solid', fgColor='FDECEA')
    amarelo = PatternFill('solid', fgColor='FFFBEA')
    for d in range(1, _cal.monthrange(ano, mes)[1] + 1):
        dia = date(ano, mes, d)
        wd = dia.weekday()
        fer = feriados.get(dia)
        prev = 0 if fer else previsto_por_dia.get(wd, 0)
        ws.append([dia, semana[wd], None, None, None, None, time(prev // 60, prev % 60),
                   f'Feriado — {fer}' if fer else None])
        r = ws.max_row
        for col, cel in enumerate(ws[r], start=1):
            cel.border = Border(top=fino, bottom=fino, left=fino, right=fino)
            cel.alignment = Alignment(horizontal='center' if col < 8 else 'left')
            if fer:
                cel.fill = rosa
            elif wd == 6:
                cel.fill = cinza
            elif 3 <= col <= 6:
                cel.fill = amarelo
        ws.cell(r, 1).number_format = 'DD/MM/YYYY'
        for col in range(3, 8):
            ws.cell(r, col).number_format = 'HH:MM'

    ultima = ws.max_row
    dv = DataValidation(type='time', operator='between', formula1='0', formula2='0.999305',
                        allow_blank=True, showErrorMessage=True,
                        errorTitle='Horário inválido', error='Digite o horário como 07:30.')
    ws.add_data_validation(dv)
    dv.add(f'C{linha_cab + 1}:G{ultima}')
    for letra, larg in zip('ABCDEFGH', (12, 14, 10, 12, 12, 10, 11, 38)):
        ws.column_dimensions[letra].width = larg
    ws.freeze_panes = f'C{linha_cab + 1}'
    ws.print_title_rows = f'{linha_cab}:{linha_cab}'
    ws.page_setup.orientation = 'landscape'
    ws.page_setup.fitToWidth = 1

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def trabalha_domingo(funcionario) -> bool:
    """Domingo é folga, a não ser que a escala do funcionário tenha jornada no domingo."""
    return bool(funcionario) and funcionario.jornadas.filter(dia_semana=6).exists()
